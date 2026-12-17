#!/usr/bin/env python3
"""USB Buddy: a small web dashboard for the USB drives plugged into a Proxmox host.

Shows each USB drive (model, serial, size, SMART health when the adapter passes it through), its partitions
(filesystem, label, used/free), and lets you mount (read-only by default), browse, unmount and eject them.
Mounts go under USBBUDDY_ROOT (default /srv), which the "files" LXC already sees, so Samba shares them.

Runs as root on the host (it has to: an unprivileged container can't see or mount host disks).
Python standard library only. Settings come from /etc/usb-buddy/env (see deploy/usb-buddy.service).
"""
import base64
import hmac
import json
import mimetypes
import os
import pwd
import re
import shutil
import stat
import subprocess
import threading
import time
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
STATIC = HERE / "static"

BIND = os.environ.get("USBBUDDY_BIND", "127.0.0.1")
PORT = int(os.environ.get("USBBUDDY_PORT", "8099"))
ROOT = Path(os.environ.get("USBBUDDY_ROOT", "/srv"))
LXC_PATH = os.environ.get("USBBUDDY_LXC_PATH", "/srv/files")      # where ROOT shows up inside the files LXC
SHARE_UID = os.environ.get("USBBUDDY_UID", "100000")              # root inside an unprivileged LXC
SHARE_GID = os.environ.get("USBBUDDY_GID", "100000")
DATA = Path(os.environ.get("USBBUDDY_DATA", "/var/lib/usb-buddy"))
UPDATE_DIR = DATA / "update"
SRC = Path(os.environ.get("USBBUDDY_SRC", str(HERE)))
PASSWORD = os.environ.get("USBBUDDY_PASSWORD", "")               # optional: basic auth, any user name

NAME_RE = re.compile(r"^[a-z0-9]{2,32}$")          # kernel names like sdb, sdb1, nvme0n1p2
MOUNTABLE = {"vfat", "exfat", "ntfs", "ext2", "ext3", "ext4", "xfs", "btrfs", "hfsplus", "iso9660", "udf", "f2fs"}
ALWAYS_RO = {"iso9660", "udf"}
FS_NICE = {
    "vfat": "FAT32", "exfat": "exFAT", "ntfs": "NTFS", "ext2": "ext2", "ext3": "ext3", "ext4": "ext4", "xfs": "XFS",
    "btrfs": "Btrfs", "hfsplus": "Mac (HFS+)", "iso9660": "CD/DVD image", "udf": "UDF", "f2fs": "F2FS",
    "linux_raid_member": "Linux RAID member", "zfs_member": "ZFS member", "LVM2_member": "LVM", "crypto_LUKS": "LUKS",
    "swap": "swap", "BitLocker": "BitLocker", "ufs": "UFS (BSD)", "apfs": "APFS",
}

lock = threading.RLock()          # guards state below
op_lock = threading.Lock()        # one mount/unmount/eject at a time
state = {"disks": [], "gen": 0, "updatedAt": 0}
events = []                       # recent things that happened, for the UI's animations and activity list
event_id = 0
smart_cache = {}                  # key -> {"at": t, "data": {...}}
recent_ejects = {}                # disk key -> time, so an ejected drive isn't reported as "yanked"
refresh_flag = threading.Event()
refresh_lock = threading.Lock()


# ---------------------------------------------------------------- helpers
def run(cmd, timeout=20, input_text=None):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, input=input_text)
        return p.returncode, p.stdout, p.stderr
    except FileNotFoundError:
        return 127, "", f"{cmd[0]}: not installed"
    except subprocess.TimeoutExpired:
        return 124, "", f"{cmd[0]}: timed out after {timeout}s"


def add_event(kind, title, detail="", **extra):
    global event_id
    with lock:
        event_id += 1
        events.append({"id": event_id, "kind": kind, "title": title, "detail": detail, "at": time.time(), **extra})
        del events[:-60]


def load_json(path, default):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default


def save_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True))
    os.replace(tmp, path)


MEMORY_FILE = DATA / "drives.json"
memory_lock = threading.Lock()


def memory():
    m = load_json(MEMORY_FILE, {})
    m.setdefault("disks", {})
    m.setdefault("automount", {})
    return m


def disk_key(d):
    """A stable id for a physical drive: its serial, else WWN, else model+size."""
    s = (d.get("serial") or "").strip() or (d.get("wwn") or "").strip()
    if s:
        return re.sub(r"[^A-Za-z0-9_.-]", "_", s)[:64]
    return re.sub(r"[^A-Za-z0-9_.-]", "_", f"{d.get('model') or 'disk'}-{d.get('size')}")[:64]


def unescape(s):
    """/proc/*/mount* write spaces and odd characters as octal escapes (\\040)."""
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), s)


def namespaces():
    """One (pid, mountinfo lines, container id) per mount namespace other than ours."""
    try:
        seen = {os.readlink("/proc/self/ns/mnt")}
    except OSError:
        return
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            ns = os.readlink(f"/proc/{pid}/ns/mnt")
            if ns in seen:
                continue
            seen.add(ns)
            lines = Path(f"/proc/{pid}/mountinfo").read_text().splitlines()
        except OSError:
            continue
        yield int(pid), lines, lxc_of(pid)


def parse_mountinfo(line):
    f = line.split()
    if "-" not in f or len(f) < 7:
        return None
    i = f.index("-")
    return {"majmin": f[2], "mountpoint": unescape(f[4]), "fstype": f[i + 1], "source": unescape(f[i + 2])}


def fmt_bytes(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1000 or unit == "TB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") or n >= 100 else f"{n:.1f} {unit}"
        n /= 1000


# ---------------------------------------------------------------- what's plugged in
LSBLK_COLS = ("NAME,KNAME,PATH,TYPE,TRAN,HOTPLUG,RM,SIZE,MODEL,VENDOR,SERIAL,WWN,FSTYPE,FSVER,LABEL,UUID,"
              "PARTLABEL,PARTTYPENAME,MOUNTPOINTS,RO,ROTA,MAJ:MIN")


def lsblk():
    rc, out, err = run(["lsblk", "-J", "-b", "-o", LSBLK_COLS], timeout=15)
    if rc != 0:
        raise RuntimeError(err.strip() or "lsblk failed")
    return json.loads(out).get("blockdevices", [])


def host_vgs():
    rc, out, _ = run(["vgs", "--noheadings", "-o", "vg_name,pv_name"], timeout=10)
    vgs = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2:
            vgs.setdefault(parts[0], []).append(parts[1])
    return vgs


def host_pools():
    rc, out, _ = run(["zpool", "list", "-H", "-o", "name"], timeout=10)
    return set(out.split()) if rc == 0 else set()


def mounts_of(dev):
    return [m for m in (dev.get("mountpoints") or []) if m]


def classify(v, ctx):
    """What this volume is, whether we'll mount it, and a plain-words note (plus a command to copy, if useful)."""
    fs = v.get("fstype") or ""
    label = v.get("label") or ""
    path = v.get("path")
    holders = v.get("holders") or []
    if holders:
        names = ", ".join(f"{h['name']} ({h['type']})" for h in holders)
        return False, f"In use as part of {names}. Leave it be unless you know what that is.", ""
    if fs in MOUNTABLE:
        note = ""
        if fs == "ntfs":
            note = "Windows drive. If read-write fails, Windows left it 'dirty' (Fast Startup or hibernate): read-only still works."
        if fs in ALWAYS_RO:
            note = "Disc image filesystem: read-only only."
        if fs in ("ext2", "ext3", "ext4", "xfs", "btrfs", "f2fs"):
            note = ("Linux filesystem: files keep their old owners, so inside the files LXC some may show as "
                    "'nobody'. Reading usually still works.")
        return True, note, ""
    if fs == "linux_raid_member":
        return False, (f"Part of a Linux RAID (md) set{' named ' + label if label else ''}. Old UniFi and NAS disks look "
                       "like this. I won't assemble it, so nothing resyncs or writes by accident. To peek read-only:"), (
            f"mdadm --examine {path}\n"
            f"mdadm --assemble --readonly --run /dev/md/peek {path}\n"
            f"mkdir -p /mnt/peek && mount -o ro /dev/md/peek /mnt/peek\n"
            f"# when done: umount /mnt/peek && mdadm --stop /dev/md/peek")
    if fs == "zfs_member":
        clash = label and label in ctx["pools"]
        warn = f" Picard already has a pool named '{label}', so import it under a new name." if clash else ""
        return False, f"ZFS pool member (pool '{label or '?'}'). Not imported.{warn} To peek read-only:", (
            f"zpool import -d /dev/disk/by-id            # lists what it finds\n"
            f"zpool import -o readonly=on -N -R /mnt/peek {label or 'POOLNAME'} peekpool\n"
            f"zfs mount -a   # then look in /mnt/peek\n"
            f"# when done: zpool export peekpool")
    if fs == "LVM2_member":
        vg = ""
        rc, out, _ = run(["pvs", "--noheadings", "-o", "vg_name", path], timeout=10)
        if rc == 0:
            vg = out.strip()
        if vg and vg in ctx["vgs"] and not any(p == path for p in ctx["vgs"][vg]):
            return False, (f"LVM disk whose volume group is called '{vg}', the same name as one of Picard's own "
                           "(old Proxmox disk?). Don't activate it here as-is; rename it on another machine first."), ""
        return False, f"LVM physical volume{(' in group ' + vg) if vg else ''}. Not activated.", (
            f"vgchange -ay {vg or 'VGNAME'}   # then: lvs {vg or 'VGNAME'} ; mount -o ro /dev/{vg or 'VGNAME'}/<lv> /mnt/peek")
    if fs == "crypto_LUKS":
        return False, "Encrypted (LUKS). Needs its passphrase, which I don't handle.", ""
    if fs == "BitLocker":
        return False, "BitLocker-encrypted Windows drive. Unlock it on Windows.", ""
    if fs == "swap":
        return False, "Swap space. Nothing to see here.", ""
    if fs == "ufs":
        return False, "FreeBSD UFS (pfSense or OPNsense, maybe). Linux can only read it with the ufs module.", ""
    if fs:
        return False, f"Filesystem '{fs}' isn't one I mount.", ""
    pt = v.get("parttypename") or ""
    return False, f"No filesystem found{(' (partition type: ' + pt + ')') if pt else ''}. Blank, or not something Linux recognizes.", ""


def usage(mp):
    try:
        st = os.statvfs(mp)
    except OSError:
        return None
    total = st.f_blocks * st.f_frsize
    free = st.f_bavail * st.f_frsize
    used = total - st.f_bfree * st.f_frsize
    return {"total": total, "used": used, "free": free}


def build_volume(v, ctx):
    holders = [{"name": c.get("name"), "type": c.get("type"), "mountpoints": mounts_of(c)}
               for c in (v.get("children") or [])]
    vol = {
        "kname": v.get("kname"), "path": v.get("path"), "size": v.get("size") or 0,
        "fstype": v.get("fstype") or "", "fsNice": FS_NICE.get(v.get("fstype") or "", v.get("fstype") or "none"),
        "fsver": v.get("fsver") or "", "label": v.get("label") or "", "uuid": v.get("uuid") or "",
        "partlabel": v.get("partlabel") or "", "parttype": v.get("parttypename") or "",
        "mountpoints": mounts_of(v), "holders": holders, "majmin": v.get("maj:min") or "",
    }
    vol["canMount"], vol["note"], vol["hint"] = classify(vol, ctx)
    vol["alwaysRO"] = vol["fstype"] in ALWAYS_RO
    mps = vol["mountpoints"]
    primary = next((m for m in mps if m.startswith(str(ROOT) + "/")), mps[0] if mps else "")
    vol["mountpoint"] = primary
    vol["mounted"] = bool(primary)
    vol["ours"] = primary.startswith(str(ROOT) + "/")
    vol["lxcPath"] = (LXC_PATH + primary[len(str(ROOT)):]) if vol["ours"] else ""
    vol["readonly"] = mount_is_ro(primary) if primary else False
    return vol


def mount_is_ro(mp):
    try:
        for line in Path("/proc/self/mounts").read_text().splitlines():
            f = line.split()
            if len(f) >= 4 and unescape(f[1]) == mp:
                return "ro" in f[3].split(",")
    except OSError:
        pass
    return False


def build_state():
    devs = lsblk()
    ctx = {"vgs": host_vgs(), "pools": host_pools()}
    disks = []
    for d in devs:
        if d.get("type") != "disk" or not d.get("size") or (d.get("kname") or "").startswith(("zram", "rbd")):
            continue
        usb = (d.get("tran") or "") == "usb"
        disk = {
            "kname": d.get("kname"), "path": d.get("path"), "usb": usb, "size": d.get("size") or 0,
            "model": (d.get("model") or "").strip(), "vendor": (d.get("vendor") or "").strip(),
            "serial": (d.get("serial") or "").strip(), "wwn": d.get("wwn") or "", "rota": bool(d.get("rota")),
            "removable": bool(d.get("rm")), "ro": bool(d.get("ro")),
        }
        disk["key"] = disk_key(disk)
        kids = [c for c in (d.get("children") or []) if c.get("type") == "part"]
        # no partition table: the whole disk is the filesystem (or it's blank)
        disk["volumes"] = [build_volume(c, ctx) for c in kids] if kids else [build_volume(d, ctx)]
        if not usb:   # internal disks are shown for information only
            for v in disk["volumes"]:
                v["canMount"] = False
                v["note"] = v["note"] if v["mounted"] else ""
        disks.append(disk)
    return disks


def refresh(reason=""):
    """Re-read lsblk and work out what changed (plugged / unplugged / yanked)."""
    with refresh_lock:
        _refresh()


def _refresh():
    try:
        disks = build_state()
    except Exception as e:  # noqa: BLE001 - keep the last good picture
        add_event("error", "Couldn't read the drive list", str(e))
        return
    with lock:
        old = {d["key"]: d for d in state["disks"] if d["usb"]}
        first = state["gen"] == 0
        state["disks"] = disks
        state["gen"] += 1
        state["updatedAt"] = time.time()
    new = {d["key"]: d for d in disks if d["usb"]}
    if first:
        remember(new.values(), announce=False)
        return
    for k, d in new.items():
        if k not in old:
            add_event("plugged", f"{nice_name(d)} plugged in", f"{fmt_bytes(d['size'])} on {d['path']}",
                      disk=k, size=d["size"])
    remember([d for k, d in new.items() if k not in old], announce=True)
    for k, d in old.items():
        if k in new:
            continue
        ej = recent_ejects.pop(k, 0)
        if time.time() - ej < 120:
            continue          # we already said "safe to unplug"
        if any(v["mounted"] for v in d["volumes"]):
            add_event("yanked", f"{nice_name(d)} was pulled out while mounted",
                      "Rude! I cleaned up the leftover mount. Next time hit Eject first.", disk=k)
            record_yank(d)
        else:
            add_event("unplugged", f"{nice_name(d)} unplugged", "", disk=k)


def record_yank(d):
    """Remember a drive pulled out while mounted until someone owns up to it (the big angry face), across reloads and
    restarts. Also keeps the score: how many yanks, and how long the streak was before this one."""
    now = time.time()
    with memory_lock:
        m = memory()
        prev = m.get("lastYankAt")
        m["yankCount"] = m.get("yankCount", 0) + 1
        m["lastYankAt"] = now
        pending = m.setdefault("yanks", [])
        pending.append({"key": d["key"], "name": nice_name(d), "at": now, "streak": (now - prev) if prev else None,
                        "mountpoints": [mp for v in d["volumes"] for mp in v["mountpoints"]]})
        del pending[:-10]
        save_json(MEMORY_FILE, m)


def nice_name(d):
    m = memory()["disks"].get(d["key"], {})
    if m.get("nickname"):
        return m["nickname"]
    labels = [v["label"] for v in d.get("volumes", []) if v.get("label")]
    return labels[0] if labels else (d.get("model") or d.get("kname") or "A drive")


def remember(disks, announce):
    disks = list(disks)
    if not disks:
        return
    with memory_lock:
        m = memory()
        now = time.time()
        for d in disks:
            e = m["disks"].setdefault(d["key"], {"firstSeen": now, "timesSeen": 0})
            e["lastSeen"] = now
            e["timesSeen"] = e.get("timesSeen", 0) + (1 if announce or e.get("timesSeen", 0) == 0 else 0)
            e["model"], e["size"], e["serial"] = d["model"], d["size"], d["serial"]
            e["labels"] = sorted({v["label"] for v in d["volumes"] if v["label"]})
        save_json(MEMORY_FILE, m)


# ---------------------------------------------------------------- SMART (when the USB adapter passes it through)
def smart_for(disk):
    key = disk["key"]
    c = smart_cache.get(key)
    if c and time.time() - c["at"] < 600:
        return c["data"]
    data = {"available": False}
    for extra in ([], ["-d", "sat"]):
        rc, out, err = run(["smartctl", "-j", "-H", "-i", "-A", *extra, disk["path"]], timeout=25)
        try:
            j = json.loads(out)
        except ValueError:
            continue
        if "smart_status" not in j and "temperature" not in j and "power_on_time" not in j:
            continue
        data = {"available": True,
                "passed": (j.get("smart_status") or {}).get("passed"),
                "temp": (j.get("temperature") or {}).get("current"),
                "hours": (j.get("power_on_time") or {}).get("hours"),
                "reallocated": None, "pending": None}
        for a in ((j.get("ata_smart_attributes") or {}).get("table") or []):
            if a.get("id") == 5:
                data["reallocated"] = (a.get("raw") or {}).get("value")
            if a.get("id") == 197:
                data["pending"] = (a.get("raw") or {}).get("value")
        break
    smart_cache[key] = {"at": time.time(), "data": data}
    return data


def smart_worker():
    while True:
        with lock:
            disks = [d for d in state["disks"] if d["usb"]]
        for d in disks:
            c = smart_cache.get(d["key"])
            if not c or time.time() - c["at"] > 600:
                smart_for(d)
        time.sleep(5)


# ---------------------------------------------------------------- who's using a mount
def lxc_of(pid):
    try:
        cg = Path(f"/proc/{pid}/cgroup").read_text()
    except OSError:
        return None
    m = re.search(r"/lxc(?:\.payload)?[./](\d+)", cg)
    return m.group(1) if m else None


def who_uses(mp):
    """Processes (on Picard or in any container) with a file, folder or mapping open on the filesystem at mp."""
    try:
        dev = os.stat(mp).st_dev
    except OSError:
        return []
    majmin = f"{os.major(dev):02x}:{os.minor(dev):02x}"
    me = os.getpid()
    found = {}
    for pid in os.listdir("/proc"):
        if not pid.isdigit() or int(pid) == me:
            continue
        base = f"/proc/{pid}"
        hits = []
        for what in ("cwd", "root", "exe"):
            try:
                if os.stat(f"{base}/{what}").st_dev == dev:
                    hits.append(f"{'working folder' if what == 'cwd' else what}: {os.readlink(f'{base}/{what}')}")
            except OSError:
                pass
        try:
            for fd in os.listdir(f"{base}/fd"):
                try:
                    if os.stat(f"{base}/fd/{fd}").st_dev == dev:
                        hits.append(f"open file: {os.readlink(f'{base}/fd/{fd}')}")
                except OSError:
                    pass
        except OSError:
            pass
        try:
            with open(f"{base}/maps") as f:
                for line in f:
                    p = line.split()
                    if len(p) >= 6 and p[3] == majmin:
                        hits.append(f"mapped: {p[5]}")
                        break
        except OSError:
            pass
        if hits:
            try:
                comm = Path(f"{base}/comm").read_text().strip()
                uid = int(re.search(r"^Uid:\s+(\d+)", Path(f"{base}/status").read_text(), re.M).group(1))
            except (OSError, AttributeError):
                continue
            try:
                user = pwd.getpwuid(uid).pw_name
            except KeyError:
                user = f"uid {uid}" + (" (root in a container)" if uid == 100000 else "")
            ct = lxc_of(pid)
            found[pid] = {"pid": int(pid), "name": comm, "user": user, "container": ct, "what": hits[:4],
                          "smb": comm.startswith("smbd")}
    return sorted(found.values(), key=lambda p: p["pid"])


def other_namespace_mounts(vol):
    """Copies of this mount inside other mount namespaces (the files LXC's /srv/files/<name>, mostly)."""
    out = []
    for pid, lines, ct in namespaces():
        for line in lines:
            m = parse_mountinfo(line)
            if m and (m["majmin"] == vol["majmin"] or m["source"] == vol["path"]):
                out.append({"pid": pid, "mountpoint": m["mountpoint"], "container": ct})
    return out


# ---------------------------------------------------------------- mount / unmount / eject
def find(kname):
    if not NAME_RE.match(kname or ""):
        raise ValueError("That isn't a drive name I know.")
    with lock:
        for d in state["disks"]:
            if d["kname"] == kname:
                return d, None
            for v in d["volumes"]:
                if v["kname"] == kname:
                    return d, v
    raise LookupError("That drive isn't plugged in any more.")


def clean_name(name):
    """Turn a label or nickname into a safe folder name (no slashes, no leading dots, sensible length)."""
    return re.sub(r"[^A-Za-z0-9 ._-]", "_", name or "").strip(" .")[:48]


def folder_base(disk, vol, mem=None):
    """The folder a volume should live in under ROOT: the drive's nickname if it has one, else its label/UUID/kname.
    A drive with several partitions gets the nickname for the first and nickname-<label or partN> for the rest."""
    fallback = clean_name(vol["label"] or vol["uuid"] or vol["kname"]) or vol["kname"]
    nick = clean_name(((mem or memory())["disks"].get(disk["key"]) or {}).get("nickname", ""))
    if not nick:
        return fallback
    mountable = [v for v in disk["volumes"] if v["canMount"]] or disk["volumes"]
    if not mountable or mountable[0]["kname"] == vol["kname"]:
        return nick
    num = re.search(r"(\d+)$", vol["kname"])
    extra = vol["label"] or (f"part{num.group(1)}" if num else vol["kname"])
    return clean_name(f"{nick}-{extra}") or fallback


def pick_dir(vol, base=None, keep=None):
    """A free folder under ROOT for this volume. keep: the folder it's already mounted at, which counts as free."""
    base = (base or clean_name(vol["label"] or vol["uuid"] or vol["kname"]) or vol["kname"])[:48]
    keep = Path(keep) if keep else None
    for i in range(1, 50):
        name = base if i == 1 else f"{base}-{i}"
        p = ROOT / name
        if keep and p == keep:
            return p
        if not p.exists():
            return p
        if p.is_dir() and not os.path.ismount(p) and not any(p.iterdir()):
            return p       # an empty leftover folder is fine to reuse
    raise RuntimeError("Couldn't find a free folder name under " + str(ROOT))


def mount_options(fs, mode):
    opts = [mode, "nosuid", "nodev", "noatime"]
    share = [f"uid={SHARE_UID}", f"gid={SHARE_GID}", "umask=000"]
    if fs == "vfat":
        opts += share + ["utf8", "shortname=mixed"] + (["flush"] if mode == "rw" else [])
    elif fs == "exfat":
        opts += share
    elif fs == "ntfs":
        opts += share
    elif fs in ("ext3", "ext4") and mode == "ro":
        opts.append("noload")              # don't replay the journal: a real hands-off read-only look
    elif fs == "xfs" and mode == "ro":
        opts.append("norecovery")
    return opts


def do_mount(kname, mode, quiet=False):
    mode = "rw" if mode == "rw" else "ro"
    disk, vol = find(kname)
    if not disk["usb"] or vol is None:
        raise ValueError("I only mount partitions on USB drives.")
    if not vol["canMount"]:
        raise ValueError("I don't mount that kind of partition. " + vol["note"])
    if vol["mounted"]:
        raise ValueError(f"Already mounted at {vol['mountpoint']}.")
    if vol["fstype"] in ALWAYS_RO:
        mode = "ro"
    mp = pick_dir(vol, folder_base(disk, vol))
    mp.mkdir(parents=True, exist_ok=True)
    fstype = "ntfs3" if vol["fstype"] == "ntfs" else vol["fstype"]
    rc, out, err = run(["mount", "-t", fstype, "-o", ",".join(mount_options(vol["fstype"], mode)), vol["path"], str(mp)],
                       timeout=120)
    if rc != 0:
        try:
            mp.rmdir()
        except OSError:
            pass
        msg = (err or out).strip()
        if vol["fstype"] == "ntfs" and mode == "rw" and ("dirty" in msg or "force" in msg):
            msg += ("\nWindows left this drive marked 'in use' (Fast Startup or hibernate). Mount it read-only, or "
                    "plug it into Windows and shut down properly.")
        raise RuntimeError(msg or "mount failed")
    refresh()
    if not quiet:
        add_event("mounted", f"Mounted {vol['label'] or vol['kname']}", f"{mp} ({'read-write' if mode == 'rw' else 'read-only'})",
                  disk=disk["key"])
    return {"mountpoint": str(mp), "mode": mode}


def do_unmount(kname, quiet=False):
    disk, vol = find(kname)
    if vol is None:
        raise ValueError("Pick a partition to unmount.")
    if not disk["usb"]:
        raise ValueError("That's an internal disk; I leave those alone.")
    if not vol["mounted"]:
        return {"ok": True, "already": True}
    r = unmount_vol(disk, vol)
    if r.get("ok") and not quiet:
        add_event("unmounted", f"Unmounted {vol['label'] or vol['kname']}", ", ".join(r["unmounted"]), disk=disk["key"])
    return r


def unmount_vol(disk, vol):
    """Unmount every mount of one volume, on Picard and in other namespaces (the files LXC). Refuses if anything is busy."""
    results = []
    for mp in sorted(vol["mountpoints"], key=len, reverse=True):
        busy = who_uses(mp)
        if busy:
            return {"ok": False, "busy": busy, "mountpoint": mp}
        rc, out, err = run(["umount", mp], timeout=120)
        if rc != 0:
            busy = who_uses(mp)
            if busy:
                return {"ok": False, "busy": busy, "mountpoint": mp}
            raise RuntimeError((err or out).strip() or "umount failed")
        results.append(mp)
        if mp.startswith(str(ROOT) + "/"):
            try:
                os.rmdir(mp)
            except OSError:
                pass
    # Copies that stayed behind in other namespaces (e.g. the files LXC) still hold the drive: unmount those too.
    leftovers = []
    for m in other_namespace_mounts(vol):
        rc, out, err = run(["nsenter", "-t", str(m["pid"]), "-m", "--", "umount", m["mountpoint"]], timeout=60)
        where = f"container {m['container']}" if m["container"] else f"process {m['pid']}"
        if rc != 0:
            leftovers.append(f"{m['mountpoint']} in {where}: {(err or out).strip()}")
    refresh()
    if leftovers:
        return {"ok": False, "error": "Unmounted on Picard, but a copy is still mounted elsewhere:\n" + "\n".join(leftovers)}
    return {"ok": True, "unmounted": results}


def move_to_nickname(key):
    """After a drive is renamed: move each of its mounts under ROOT to the folder its new name asks for.
    Busy mounts stay put (we never yank a drive from under someone) and get the new folder on their next mount."""
    with lock:
        disk = next((d for d in state["disks"] if d["key"] == key and d["usb"]), None)
    if disk is None:
        return []
    name = nice_name(disk)
    mem = memory()
    results = []
    for vol in disk["volumes"]:
        if not (vol["mounted"] and vol["ours"]):
            continue
        old = vol["mountpoint"]
        new = pick_dir(vol, folder_base(disk, vol, mem), keep=old)
        if str(new) == old:
            continue
        mode = "ro" if vol["readonly"] else "rw"
        others = [m for m in vol["mountpoints"] if not m.startswith(str(ROOT) + "/")]
        busy = [] if others else [b for m in vol["mountpoints"] for b in who_uses(m)]
        if others or busy:
            who = ", ".join(sorted({b["name"] for b in busy})) or "another mount outside " + str(ROOT)
            msg = (f"{who} {'is' if len(busy) <= 1 else 'are'} still using it, so it stays at {old} for now. "
                   f"Next time it's mounted, it moves into {new}.")
            add_event("renamed", f"{name}: new name, same old folder (for now)", msg, disk=key)
            results.append({"kname": vol["kname"], "moved": False, "from": old, "to": str(new), "busy": busy,
                            "message": msg})
            continue
        try:
            r = do_unmount(vol["kname"], quiet=True)
        except Exception as e:  # noqa: BLE001
            msg = f"Couldn't unmount it from {old} ({e}), so it stays there. It moves into {new} on its next mount."
            add_event("renamed", f"{name}: new name, same old folder (for now)", msg, disk=key)
            results.append({"kname": vol["kname"], "moved": False, "from": old, "to": str(new), "message": msg})
            continue
        if not r.get("ok") and r.get("busy"):
            msg = f"Something grabbed it just as I tried, so it stays at {old}. It moves into {new} on its next mount."
            add_event("renamed", f"{name}: new name, same old folder (for now)", msg, disk=key)
            results.append({"kname": vol["kname"], "moved": False, "from": old, "to": str(new), "busy": r["busy"],
                            "message": msg})
            continue
        try:
            m = do_mount(vol["kname"], mode, quiet=True)
        except Exception as e:  # noqa: BLE001
            msg = f"I unmounted it from {old} but couldn't mount it again: {e}. Hit Mount to try again."
            add_event("error", f"Moving {name} to its new folder went sideways", msg, disk=key)
            results.append({"kname": vol["kname"], "moved": False, "from": old, "to": str(new), "error": msg})
            continue
        how = "read-write" if m["mode"] == "rw" else "read-only"
        msg = f"{old} → {m['mountpoint']} ({how}). Same drive, new name on the door."
        if r.get("error"):
            msg += " " + r["error"]
        add_event("moved", f"📦 {name} moved into its new folder", msg, disk=key)
        results.append({"kname": vol["kname"], "moved": True, "from": old, "to": m["mountpoint"], "mode": m["mode"],
                        "message": msg})
    return results


def do_eject(kname):
    disk, vol = find(kname)
    if vol is not None or not disk["usb"]:
        raise ValueError("Pick a USB drive to eject.")
    for v in disk["volumes"]:
        if v["holders"]:
            raise ValueError(f"{v['kname']} is in use by {', '.join(h['name'] for h in v['holders'])}. Stop that first.")
        for mp in v["mountpoints"]:
            busy = who_uses(mp)
            if busy:
                return {"ok": False, "busy": busy, "mountpoint": mp}
    for v in disk["volumes"]:
        if v["mounted"]:
            r = do_unmount(v["kname"], quiet=True)
            if not r.get("ok"):
                return r
    run(["sync"], timeout=120)
    dev = disk["kname"]
    recent_ejects[disk["key"]] = time.time()
    try:
        Path(f"/sys/block/{dev}/device/delete").write_text("1")
        powered = True
    except OSError:
        recent_ejects.pop(disk["key"], None)
        powered = False
    add_event("ejected", f"{nice_name(disk)} is safe to unplug",
              "Unmounted, flushed and powered down." if powered else
              "Unmounted and flushed. It didn't power down, but it's safe to unplug.", disk=disk["key"])
    refresh()
    return {"ok": True, "poweredOff": powered}


# ---------------------------------------------------------------- format: wipe a USB drive and start fresh
BASIC_DATA = "EBD0A0A2-B9E5-4433-87C0-68B6B72699C7"      # GPT "Microsoft basic data": what Windows and Macs expect
LINUX_DATA = "0FC63DAF-8483-4772-8E79-3D69D8477DE4"
FORMATS = {   # order = order in the dialog; the first one is the default
    "exfat": {"nice": "exFAT", "tool": "mkfs.exfat", "pkg": "exfatprogs", "labelMax": 11, "dos": "7", "gpt": BASIC_DATA,
              "blurb": "Windows, Mac and Linux. Big files are fine. The best pick for moving stuff around."},
    "vfat": {"nice": "FAT32", "tool": "mkfs.vfat", "pkg": "dosfstools", "labelMax": 11, "dos": "c", "gpt": BASIC_DATA,
             "blurb": "For old gear: car stereos, TVs, 3D printers, BIOS updates. No single file over 4 GB."},
    "ntfs": {"nice": "NTFS", "tool": "mkfs.ntfs", "pkg": "ntfs-3g", "labelMax": 32, "dos": "7", "gpt": BASIC_DATA,
             "blurb": "Windows' own. Macs can only read it, and Linux gets grumpy if it's pulled without ejecting."},
    "ext4": {"nice": "ext4", "tool": "mkfs.ext4", "pkg": "e2fsprogs", "labelMax": 16, "dos": "83", "gpt": LINUX_DATA,
             "blurb": "Linux only. Windows and Macs won't read it without extra software."},
}


def format_tools():
    have_sfdisk = bool(shutil.which("sfdisk"))
    out = []
    for fs, f in FORMATS.items():
        missing = [t for t, ok in (("fdisk", have_sfdisk), (f["pkg"], bool(shutil.which(f["tool"])))) if not ok]
        out.append({"fs": fs, "nice": f["nice"], "blurb": f["blurb"], "labelMax": f["labelMax"], "ok": not missing,
                    "install": f"apt install {' '.join(missing)}" if missing else ""})
    return out


def fs_label(fs, name):
    """The volume label a filesystem will take: plain letters, digits, spaces, _ and -, cut to its length limit."""
    s = re.sub(r"[^A-Za-z0-9 _-]", "", name or "").strip()
    if fs == "vfat":
        s = s.upper()       # FAT labels are upper-case; Windows would shout it anyway
    return s[:FORMATS[fs]["labelMax"]].strip()


def parent_disk(dev):
    """The whole-disk kernel name behind a device path (/dev/sdb1 -> sdb, /dev/disk/by-id/... -> sdc)."""
    name = os.path.basename(os.path.realpath(dev))
    p = Path("/sys/class/block") / name
    if (p / "partition").exists():
        return os.path.basename(os.path.realpath(p / ".."))
    return name


def protected_reasons(disk):
    """Everything that makes this disk off-limits for formatting. Empty list = OK to wipe."""
    k = disk["kname"]
    reasons = []
    if not disk["usb"]:
        reasons.append("It isn't a USB drive. I only ever format USB drives.")
    if disk["ro"]:
        reasons.append("It's write-protected. If it has a little lock switch, slide it off.")
    for v in disk["volumes"]:
        for h in v["holders"]:
            reasons.append(f"{v['kname']} is part of {h['name']} ({h['type']}): RAID, LVM or encryption is using it.")
    try:
        if any(os.listdir(f"/sys/block/{k}/holders")):
            reasons.append("Something (RAID, LVM or device-mapper) holds the whole disk.")
    except OSError:
        pass
    # Mounted anywhere outside our folder (/, /boot, a Proxmox storage, something you mounted by hand)
    try:
        lines = Path("/proc/self/mountinfo").read_text().splitlines()
    except OSError:
        lines = []
    for line in lines:
        m = parse_mountinfo(line)
        if not m or not m["source"].startswith("/dev/"):
            continue
        try:
            pd = parent_disk(m["source"])
        except OSError:
            continue
        if pd == k and not m["mountpoint"].startswith(str(ROOT) + "/"):
            what = "Picard's own system disk" if m["mountpoint"] in ("/", "/boot", "/boot/efi", "/usr", "/var") else "mounted"
            reasons.append(f"{m['source']} is {what} at {m['mountpoint']}, outside {ROOT}. Unmount it there first.")
    try:
        for line in Path("/proc/swaps").read_text().splitlines()[1:]:
            dev = line.split()[0] if line.split() else ""
            if dev.startswith("/dev/") and parent_disk(dev) == k:
                reasons.append(f"{dev} is in use as swap.")
    except OSError:
        pass
    rc, out, _ = run(["zpool", "status", "-P", "-L"], timeout=15)
    if rc == 0:
        for tok in out.split():
            if tok.startswith("/dev/"):
                try:
                    if parent_disk(tok) == k:
                        reasons.append(f"{tok} belongs to an imported ZFS pool.")
                except OSError:
                    pass
    return sorted(set(reasons))


def wait_for_partition(path, timeout=20):
    """The new partition on this disk, once the kernel and udev have both caught up."""
    kname = os.path.basename(path)
    t0 = time.time()
    while time.time() - t0 < timeout:
        rc, out, _ = run(["lsblk", "-J", "-b", "-o", "KNAME,PATH,TYPE", path], timeout=10)
        nodes = []
        try:
            todo = list(json.loads(out).get("blockdevices", []))
        except ValueError:
            todo = []
        while todo:
            n = todo.pop(0)
            nodes.append(n)
            todo += n.get("children") or []
        kids = []
        for n in nodes:
            try:
                if n.get("type") == "part" and parent_disk(n["path"]) == kname:
                    kids.append(n)
            except OSError:
                pass
        if kids and os.path.exists(kids[0]["path"]) and stat.S_ISBLK(os.stat(kids[0]["path"]).st_mode):
            return kids[0]
        run(["partx", "-u", path], timeout=15)
        time.sleep(1)
    raise RuntimeError("Wrote the new partition table, but the new partition never showed up. Unplug it, plug it back "
                       "in and try again.")


def mkfs_cmd(fs, label, part):
    lab = {"exfat": ["-L", label], "vfat": ["-n", label], "ntfs": ["-L", label], "ext4": ["-L", label]}[fs] if label else []
    if fs == "exfat":
        return ["mkfs.exfat", *lab, part]
    if fs == "vfat":
        return ["mkfs.vfat", "-F", "32", *lab, part]
    if fs == "ntfs":
        return ["mkfs.ntfs", "-f", "-q", *lab, part]      # -f: quick (don't zero the whole drive)
    # ext4: no space held back for root (it's a data drive) and the top folder owned by root-in-the-LXC, so the
    # files share can write to it
    return ["mkfs.ext4", "-F", "-q", "-m", "0", "-E", f"root_owner={SHARE_UID}:{SHARE_GID}", *lab, part]


def do_format(body):
    """Wipe a USB drive: one partition, one fresh filesystem, optionally a new name, optionally mounted read-write.
    Only after the caller typed the drive's current name exactly."""
    fs = body.get("fs", "exfat")
    if fs not in FORMATS:
        raise ValueError("Pick exFAT, FAT32, NTFS or ext4.")
    tool = next(t for t in format_tools() if t["fs"] == fs)
    if not tool["ok"]:
        raise ValueError(f"Picard is missing the tools for {tool['nice']}. On Picard, as root: {tool['install']}")
    name = str(body.get("name", "")).strip()[:40]
    refresh()
    disk, vol = find(str(body.get("dev", "")))
    if vol is not None:
        raise ValueError("Format works on the whole drive, not one partition.")
    if body.get("key") and body["key"] != disk["key"]:
        raise LookupError("That's not the drive you were looking at any more (was it swapped?). Reload and try again.")
    want = nice_name(disk)
    if str(body.get("confirm", "")) != want:
        raise ValueError(f"The name doesn't match, so I didn't touch it. Type “{want}” exactly.")
    reasons = protected_reasons(disk)
    if reasons:
        raise ValueError("Not formatting this one:\n" + "\n".join(reasons))

    # 1. Let go of it everywhere: Picard, the files LXC (so Samba lets go too)
    old_uuids = [v["uuid"] for v in disk["volumes"] if v["uuid"]]
    for v in disk["volumes"]:
        if v["mounted"] or other_namespace_mounts(v):
            r = unmount_vol(disk, v)
            if not r.get("ok"):
                return r
    refresh()
    disk, _ = find(disk["kname"])
    still = [m for v in disk["volumes"] for m in v["mountpoints"]] + \
            [m["mountpoint"] for v in disk["volumes"] for m in other_namespace_mounts(v)]
    if still or protected_reasons(disk):
        raise RuntimeError("It's still mounted somewhere, so I stopped before erasing anything: " + ", ".join(still))
    run(["sync"], timeout=120)

    # 2. Wipe old signatures, write a fresh partition table with one partition
    path = disk["path"]
    for v in disk["volumes"]:
        if v["kname"] != disk["kname"]:
            run(["wipefs", "-a", "-q", v["path"]], timeout=60)
    rc, out, err = run(["wipefs", "-a", "-q", path], timeout=60)
    if rc != 0:
        raise RuntimeError("Couldn't clear the old filesystem signatures: " + (err or out).strip())
    table = "gpt" if disk["size"] > 2 * 1024 ** 4 else "dos"      # MBR for old-gear friendliness, GPT past 2 TB
    rc, out, err = run(["sfdisk", "-q", "--wipe", "always", "--wipe-partitions", "always", path],
                       input_text=f"label: {table}\n,,{FORMATS[fs][table]}\n", timeout=120)
    if rc != 0:
        raise RuntimeError("Couldn't write a new partition table: " + (err or out).strip())
    run(["udevadm", "settle", "-t", "10"], timeout=15)
    part = wait_for_partition(path)

    # 3. The new filesystem
    label = fs_label(fs, name)
    rc, out, err = run(mkfs_cmd(fs, label, part["path"]), timeout=1800)
    if rc != 0:
        raise RuntimeError(f"The drive is wiped, but making the {FORMATS[fs]['nice']} filesystem failed: "
                           + (err or out).strip()[-800:])
    run(["udevadm", "settle", "-t", "10"], timeout=15)

    # 4. Remember the new name; old auto-mount choices pointed at filesystems that no longer exist
    with memory_lock:
        m = memory()
        e = m["disks"].setdefault(disk["key"], {"firstSeen": time.time(), "timesSeen": 1})
        e["nickname"] = name
        e["formatted"] = {"at": time.time(), "fs": fs}
        for u in old_uuids:
            m["automount"].pop(u, None)
        save_json(MEMORY_FILE, m)
    refresh()
    result = {"ok": True, "fs": fs, "fsNice": FORMATS[fs]["nice"], "label": label, "path": part["path"], "table": table}
    who = name or label or disk["model"] or disk["kname"]
    if body.get("mount", True):
        try:
            result.update(do_mount(part["kname"], "rw", quiet=True))
        except Exception as e:  # noqa: BLE001
            result["mountError"] = str(e)
    add_event("formatted", f"🧹 {who} is squeaky clean",
              f"{FORMATS[fs]['nice']} on {part['path']}" + (f", mounted at {result['mountpoint']}" if result.get("mountpoint") else ""),
              disk=disk["key"])
    return result


# ---------------------------------------------------------------- background: watch for plug-ins, auto-mount, tidy up
def udev_watcher():
    while True:
        try:
            p = subprocess.Popen(["udevadm", "monitor", "--udev", "--subsystem-match=block"],
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
            for line in p.stdout:
                if line.startswith("UDEV"):
                    refresh_flag.set()
        except OSError:
            pass
        time.sleep(5)


def tidy_stale_mounts():
    """A drive pulled out while mounted leaves a dead mount behind (on Picard and in the LXC): lazily unmount it."""
    def dead(m):
        return m and m["source"].startswith("/dev/sd") and not os.path.exists(m["source"])
    try:
        lines = Path("/proc/self/mountinfo").read_text().splitlines()
    except OSError:
        lines = []
    for line in lines:
        m = parse_mountinfo(line)
        if dead(m) and m["mountpoint"].startswith(str(ROOT) + "/"):
            run(["umount", "-l", m["mountpoint"]], timeout=30)
            try:
                os.rmdir(m["mountpoint"])
            except OSError:
                pass
    for pid, lines, ct in namespaces():
        for line in lines:
            m = parse_mountinfo(line)
            if dead(m) and m["fstype"] in MOUNTABLE | {"ntfs3"}:
                run(["nsenter", "-t", str(pid), "-m", "--", "umount", "-l", m["mountpoint"]], timeout=30)


def automount_new():
    am = memory()["automount"]
    if not am:
        return
    with lock:
        vols = [v for d in state["disks"] if d["usb"] for v in d["volumes"]]
    for v in vols:
        mode = am.get(v["uuid"]) if v["uuid"] else None
        if mode in ("ro", "rw") and v["canMount"] and not v["mounted"]:
            try:
                with op_lock:
                    r = do_mount(v["kname"], mode, quiet=True)
                add_event("mounted", f"Auto-mounted {v['label'] or v['kname']}", f"{r['mountpoint']} ({'read-write' if r['mode'] == 'rw' else 'read-only'})")
            except Exception as e:  # noqa: BLE001
                add_event("error", f"Auto-mount of {v['label'] or v['kname']} failed", str(e))


def monitor():
    last_check = 0
    while True:
        refresh_flag.wait(timeout=10)
        if refresh_flag.is_set():
            refresh_flag.clear()
            time.sleep(1)                 # let a burst of events finish
            run(["udevadm", "settle", "-t", "10"], timeout=15)
        tidy_stale_mounts()
        refresh()
        automount_new()
        if time.time() - last_check > 86400:
            last_check = time.time()
            request_update("check")


# ---------------------------------------------------------------- browsing a mounted drive
def safe_path(vol, rel):
    if not vol["mounted"]:
        raise ValueError("Mount it first.")
    base = Path(vol["mountpoint"]).resolve()
    target = (base / (rel or "").lstrip("/")).resolve()
    if target != base and base not in target.parents:
        raise ValueError("That's outside the drive.")
    return base, target


def browse(kname, rel):
    disk, vol = find(kname)
    if vol is None:
        raise ValueError("Pick a partition.")
    base, target = safe_path(vol, rel)
    if not target.is_dir():
        raise ValueError("Not a folder.")
    items = []
    with os.scandir(target) as it:
        for e in it:
            try:
                st = e.stat(follow_symlinks=False)
            except OSError:
                continue
            isdir = stat.S_ISDIR(st.st_mode)
            items.append({"name": e.name, "dir": isdir, "size": 0 if isdir else st.st_size, "mtime": st.st_mtime,
                          "link": stat.S_ISLNK(st.st_mode)})
            if len(items) >= 5000:
                break
    items.sort(key=lambda i: (not i["dir"], i["name"].lower()))
    rel_out = str(target.relative_to(base))
    return {"path": "" if rel_out == "." else rel_out, "items": items, "truncated": len(items) >= 5000,
            "mountpoint": vol["mountpoint"]}


def folder_size(kname, rel):
    disk, vol = find(kname)
    base, target = safe_path(vol, rel)
    total, files, t0 = 0, 0, time.time()
    for dirpath, dirnames, filenames in os.walk(target):
        for n in filenames:
            try:
                total += os.lstat(os.path.join(dirpath, n)).st_size
                files += 1
            except OSError:
                pass
        if time.time() - t0 > 20:
            return {"size": total, "files": files, "partial": True}
    return {"size": total, "files": files, "partial": False}


# ---------------------------------------------------------------- updates from GitHub
def version():
    v = load_json(DATA / "version.json", None)
    if v:
        return v
    rc, out, _ = run(["git", "-C", str(SRC), "log", "-1", "--format=%H%n%h%n%s%n%cI"], timeout=10)
    if rc == 0:
        h, short, subject, date = (out.splitlines() + [""] * 4)[:4]
        return {"hash": h, "short": short, "subject": subject, "date": date}
    return {"short": "local", "subject": "installed from a folder (not a git checkout)"}


def update_info():
    git_ok = (SRC / ".git").is_dir()
    st = load_json(UPDATE_DIR / "status.json", None)
    running = run(["systemctl", "is-active", "--quiet", "usb-buddy-updater"], timeout=5)[0] == 0
    return {"enabled": git_ok and Path("/usr/local/bin/usb-buddy-updater").exists(), "status": st,
            "running": running, "version": version()}


def request_update(what):
    if not Path("/usr/local/bin/usb-buddy-updater").exists() or not (SRC / ".git").is_dir():
        return False
    if run(["systemctl", "is-active", "--quiet", "usb-buddy-updater"], timeout=5)[0] == 0:
        return True
    rc, out, err = run(["systemd-run", "--unit=usb-buddy-updater", "--collect", "--quiet",
                        "/usr/local/bin/usb-buddy-updater", what], timeout=15)
    return rc == 0


# ---------------------------------------------------------------- the web side
def snapshot():
    with lock:
        disks = json.loads(json.dumps(state["disks"]))
        evs = list(events)
        gen = state["gen"]
    mem = memory()
    for d in disks:
        m = mem["disks"].get(d["key"], {})
        d["nickname"], d["note"] = m.get("nickname", ""), m.get("note", "")
        d["timesSeen"], d["firstSeen"] = m.get("timesSeen", 0), m.get("firstSeen")
        d["smart"] = (smart_cache.get(d["key"]) or {}).get("data") if d["usb"] else None
        for v in d["volumes"]:
            v["usage"] = usage(v["mountpoint"]) if v["mounted"] else None
            v["folder"] = str(ROOT / folder_base(d, v, mem)) if d["usb"] and v["canMount"] else ""
            v["automount"] = mem["automount"].get(v["uuid"], "off") if v["uuid"] else "off"
    present = {d["key"] for d in disks}
    history = [{"key": k, "present": k in present, **v} for k, v in mem["disks"].items()]
    history.sort(key=lambda h: h.get("lastSeen") or 0, reverse=True)
    return {"host": os.uname().nodename, "root": str(ROOT), "lxcPath": LXC_PATH, "gen": gen, "disks": disks,
            "events": evs, "history": history, "now": time.time(), "formats": format_tools(),
            "yanks": mem.get("yanks", []), "yankCount": mem.get("yankCount", 0), "lastYankAt": mem.get("lastYankAt")}


class Handler(BaseHTTPRequestHandler):
    server_version = "USBBuddy"

    def log_message(self, fmt, *args):  # quiet: journald doesn't need every poll
        pass

    def send_json(self, data, code=200):
        body = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def fail(self, msg, code=400):
        self.send_json({"ok": False, "error": str(msg)}, code)

    def authorized(self):
        if not PASSWORD:
            return True
        h = self.headers.get("Authorization", "")
        if h.startswith("Basic "):
            try:
                given = base64.b64decode(h[6:]).decode().split(":", 1)[-1]
                if hmac.compare_digest(given.encode(), PASSWORD.encode()):
                    return True
            except (ValueError, UnicodeDecodeError):
                pass
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="USB Buddy"')
        self.send_header("Content-Length", "0")
        self.end_headers()
        return False

    def do_GET(self):
        if not self.authorized():
            return
        u = urllib.parse.urlparse(self.path)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        try:
            if u.path in ("/", "/index.html"):
                return self.static("index.html")
            if u.path.startswith("/static/"):
                return self.static(u.path[len("/static/"):])
            if u.path == "/api/state":
                return self.send_json(snapshot())
            if u.path == "/api/browse":
                return self.send_json(browse(q.get("dev", ""), q.get("path", "")))
            if u.path == "/api/foldersize":
                return self.send_json(folder_size(q.get("dev", ""), q.get("path", "")))
            if u.path == "/api/busy":
                d, v = find(q.get("dev", ""))
                return self.send_json({"busy": who_uses(v["mountpoint"]) if v and v["mounted"] else []})
            if u.path == "/api/file":
                return self.file(q.get("dev", ""), q.get("path", ""), q.get("download") == "1")
            if u.path == "/api/update":
                return self.send_json(update_info())
            return self.fail("Not found", 404)
        except (ValueError, LookupError) as e:
            return self.fail(e)
        except Exception as e:  # noqa: BLE001
            return self.fail(e, 500)

    def do_POST(self):
        if not self.authorized():
            return
        # A custom header a cross-site page can't send without a CORS preflight (which we never answer)
        if self.headers.get("X-USB-Buddy") != "1":
            return self.fail("Missing X-USB-Buddy header", 403)
        try:
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(min(n, 65536)) or b"{}")
        except ValueError:
            return self.fail("Bad request")
        path = urllib.parse.urlparse(self.path).path
        try:
            if path == "/api/mount":
                with op_lock:
                    return self.send_json({"ok": True, **do_mount(body.get("dev", ""), body.get("mode", "ro"))})
            if path == "/api/unmount":
                with op_lock:
                    return self.send_json(do_unmount(body.get("dev", "")))
            if path == "/api/eject":
                with op_lock:
                    return self.send_json(do_eject(body.get("dev", "")))
            if path == "/api/format":
                with op_lock:
                    return self.send_json(do_format(body))
            if path == "/api/disk":
                return self.send_json(self.save_disk(body))
            if path == "/api/automount":
                return self.send_json(self.save_automount(body))
            if path == "/api/yank/ack":
                with memory_lock:
                    m = memory()
                    m["yanks"] = []
                    save_json(MEMORY_FILE, m)
                add_event("forgiven", "Apology accepted", "The angry face stands down. For now.")
                return self.send_json({"ok": True})
            if path == "/api/forget":
                return self.send_json(self.forget(body))
            if path == "/api/smart":
                d, _ = find(body.get("dev", ""))
                smart_cache.pop(d["key"], None)
                return self.send_json({"ok": True, "smart": smart_for(d)})
            if path in ("/api/update/check", "/api/update/update"):
                ok = request_update(path.rsplit("/", 1)[1])
                return self.send_json({"ok": ok} if ok else {"ok": False, "error": "Updates need a GitHub install (see README)."})
            return self.fail("Not found", 404)
        except (ValueError, LookupError) as e:
            return self.fail(e)
        except Exception as e:  # noqa: BLE001
            return self.fail(e, 500)

    def save_disk(self, body):
        key = str(body.get("key", ""))[:64]
        with memory_lock:
            m = memory()
            if key not in m["disks"]:
                raise LookupError("I don't know that drive.")
            for f in ("nickname", "note"):
                if f in body:
                    m["disks"][key][f] = str(body[f])[:500 if f == "note" else 40].strip()
            save_json(MEMORY_FILE, m)
        moves = []
        # The nickname is also the folder name: move it if it's mounted somewhere else. Saving the same name again
        # counts too, so drives mounted before nicknames were folders can be moved with one click of Save.
        if "nickname" in body:
            with op_lock:
                moves = move_to_nickname(key)
        return {"ok": True, "moves": moves}

    def save_automount(self, body):
        uuid, mode = str(body.get("uuid", ""))[:64], body.get("mode")
        if not uuid or mode not in ("off", "ro", "rw"):
            raise ValueError("Bad request")
        with memory_lock:
            m = memory()
            if mode == "off":
                m["automount"].pop(uuid, None)
            else:
                m["automount"][uuid] = mode
            save_json(MEMORY_FILE, m)
        return {"ok": True}

    def forget(self, body):
        key = str(body.get("key", ""))[:64]
        with memory_lock:
            m = memory()
            m["disks"].pop(key, None)
            save_json(MEMORY_FILE, m)
        return {"ok": True}

    def static(self, name):
        p = (STATIC / name).resolve()
        if STATIC.resolve() not in p.parents or not p.is_file():
            return self.fail("Not found", 404)
        body = p.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", mimetypes.guess_type(p.name)[0] or "application/octet-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def file(self, kname, rel, download):
        d, v = find(kname)
        if v is None:
            raise ValueError("Pick a partition.")
        base, target = safe_path(v, rel)
        if not target.is_file():
            raise ValueError("Not a file.")
        size = target.stat().st_size
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        inline = not download and (ctype.startswith(("image/", "text/", "video/", "audio/")) or ctype == "application/pdf")
        if ctype.startswith("text/") or ctype in ("application/xml",):
            ctype = "text/plain; charset=utf-8"   # show it, never run it
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(size))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "sandbox")
        fname = urllib.parse.quote(target.name)
        self.send_header("Content-Disposition", f"{'inline' if inline else 'attachment'}; filename*=UTF-8''{fname}")
        self.end_headers()
        with open(target, "rb") as f:
            shutil.copyfileobj(f, self.wfile, 1024 * 1024)


def main():
    if os.geteuid() != 0:
        print("USB Buddy has to run as root (it mounts disks).")
    DATA.mkdir(parents=True, exist_ok=True)
    UPDATE_DIR.mkdir(parents=True, exist_ok=True)
    ROOT.mkdir(parents=True, exist_ok=True)
    refresh()
    for target in (udev_watcher, monitor, smart_worker):
        threading.Thread(target=target, daemon=True).start()
    srv = ThreadingHTTPServer((BIND, PORT), Handler)
    srv.daemon_threads = True
    print(f"USB Buddy on http://{BIND}:{PORT} (mounting under {ROOT})", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
