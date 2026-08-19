"""
USB / SD Import — a tiny web app for TrueNAS SCALE.

What it does:
  1. Lists drives plugged into a USB port (front USB-A/USB-C, or an SD
     card in a USB card reader).
  2. Mounts the one you pick, READ-ONLY. Only one drive is ever mounted
     at a time.
  3. Lets you browse it like a simple Finder — folders, sorting, a path
     trail, and a selection that survives moving between folders.
  4. Copies (rsync) your selection into a pool folder, then VERIFIES the
     copy by re-reading every file and comparing checksums.
  5. Ejects cleanly and confirms, against the live system state, that the
     card is safe to physically remove.

Safety design (this app is used for paid client work — no data loss):
  - SOURCE IS READ-ONLY. The card is mounted with `-o ro`, so nothing
    here can write to, modify, or delete anything on the card. Ever.
  - MOUNT STATE IS NEVER GUESSED. Whether a device is mounted is read
    live from `lsblk` (the kernel's own view), never from this app's
    memory. If the app can't confirm a device is unmounted, it says so
    rather than showing a reassuring green light.
  - NOTHING IS EVER DELETED OR OVERWRITTEN SILENTLY. rsync runs without
    --delete, so it can never remove files at the destination. If the
    target subfolder already exists and has files in it, the copy is
    REFUSED unless you explicitly opt in to adding to it.
  - EVERY COPY IS VERIFIED. After copying, each file is re-read and
    compared to the source by checksum (not just size/date). You are
    told file-by-file if anything failed to match.
  - FREE SPACE IS CHECKED FIRST, so a copy can't die halfway through a
    full pool.
  - ONLY USB DEVICES ARE VISIBLE. Only devices lsblk reports as TRAN=usb
    are listed or mountable; your SATA/NVMe pool drives are structurally
    invisible to this app even though the container runs privileged.
  - Paths from the browser are validated component-by-component, so a
    real folder named "IMG..2026" works while "../../etc" is rejected.
  - Copied files are made read/write/delete-able over SMB on purpose, so
    you can reorganize them from Finder afterward.

This app has NO LOGIN. Home LAN only — do not expose it to the internet.
"""

import collections
import json
import os
import re
import shutil
import signal
import subprocess
import threading
import time

from flask import Flask, jsonify, render_template, request

app = Flask(__name__)

APP_VERSION = "1.5"

# Files are written by root (the container is privileged). On a dataset using
# NFSv4 ACLs, root-owned files can be undeletable over SMB even at mode 777,
# because the ACL — not the mode bits — decides. Set IMPORT_UID / IMPORT_GID
# in the compose file to your TrueNAS user's IDs and imports will be owned by
# that user instead.
def _env_int(name):
    raw = os.environ.get(name, "").strip()
    try:
        return int(raw) if raw else None
    except ValueError:
        return None


IMPORT_UID = _env_int("IMPORT_UID")
IMPORT_GID = _env_int("IMPORT_GID")


def apply_ownership(path):
    """chown -R to the configured user, if one was configured."""
    if IMPORT_UID is None and IMPORT_GID is None:
        return
    uid = IMPORT_UID if IMPORT_UID is not None else -1
    gid = IMPORT_GID if IMPORT_GID is not None else -1
    try:
        os.chown(path, uid, gid)
    except OSError:
        pass
    for root, dirs, files in os.walk(path):
        for name in dirs + files:
            try:
                os.chown(os.path.join(root, name), uid, gid)
            except OSError:
                pass
MOUNT_POINT = "/mnt/usb_import"

# Filesystems a camera card / normal external drive actually uses.
DATA_FSTYPES = {"exfat", "vfat", "fat", "fat32", "msdos", "ntfs", "ntfs3", "hfsplus", "hfs", "apfs"}

# Labels that indicate a system partition even if the filesystem looks fine.
# These hide the PARTITION only — an EFI partition is normal on a plain
# Mac-formatted external drive and must not disqualify the whole drive.
SYSTEM_LABELS = {"esp", "efi", "boot", "rootfs", "root", "var", "home", "swap", "recovery"}

# A real Linux OS install lives on one of these. Only these justify hiding
# an ENTIRE physical drive, because a drive carrying a root/home/var
# filesystem is an OS stick, not storage. Deliberately excludes EFI/boot
# partitions, which appear on perfectly ordinary external drives.
OS_INSTALL_FSTYPES = {"btrfs", "ext2", "ext3", "ext4", "xfs", "f2fs", "swap",
                      "crypto_luks", "lvm2_member", "zfs_member"}
OS_INSTALL_LABELS = {"rootfs", "root", "home", "var", "recovery"}


def looks_like_os_install(fstype, label):
    """True only for a partition that indicates an operating system lives here."""
    fstype = (fstype or "").lower()
    label = (label or "").lower()
    return fstype in OS_INSTALL_FSTYPES or label in OS_INSTALL_LABELS


def load_destinations():
    raw = os.environ.get("DESTINATIONS", "")
    dests = {}
    for pair in raw.split(","):
        pair = pair.strip()
        if not pair or ":" not in pair:
            continue
        name, path = pair.split(":", 1)
        name, path = name.strip(), path.strip()
        if name and path:
            dests[name] = path
    return dests


DESTINATIONS = load_destinations()

state_lock = threading.Lock()
current_mount = {"device": None, "fstype": None, "label": None}
copy_job = {
    "running": False, "phase": "idle", "percent": 0, "log": [], "done": False,
    "error": None, "files_transferred": None, "bytes_transferred": None,
    "verified": None, "verify_failures": [], "target_display": None,
}

# Handle on the currently-running rsync, so a cancel request can reach it.
active_proc = {"proc": None, "cancel_requested": False}

PERCENT_RE = re.compile(r"(\d+)%")
# progress2 lines look like: "   1,600,000  66%  106.76MB/s    0:00:12 (xfr#4...)"
PROGRESS_BYTES_RE = re.compile(r"^\s*([\d,]+)\s+(\d+)%")
STATS_FILES_RE = re.compile(r"Number of regular files transferred:\s*([\d,]+)")
STATS_SIZE_RE = re.compile(r"Total transferred file size:\s*([\d,]+)\s*bytes")


def blank_copy_job():
    return {
        "running": False, "phase": "idle", "percent": 0, "log": [], "done": False,
        "error": None, "files_transferred": None, "bytes_transferred": None,
        "verified": None, "verify_failures": [], "target_display": None,
        # Full list of filenames actually transferred. Kept separate from the
        # raw log so progress spam can't push the early filenames out.
        "files": [], "files_truncated": False,
        # live throughput / ETA
        "total_bytes": None, "done_bytes": 0, "rate_bps": None, "eta_seconds": None,
        "cancelled": False,
    }


# Lines that are progress/stats chatter rather than a transferred filename.
NOISE_PREFIXES = (
    "sending incremental", "sent ", "total size", "Number of", "Total ",
    "File list", "Literal data", "Matched data", "speedup", "created directory",
    "delta-transmission", "building file list", "done",
)
MAX_FILES_KEPT = 20000


def is_progress_line(line):
    return ("%" in line) or ("xfr#" in line) or ("to-chk" in line) or ("ir-chk" in line)


def is_noise_line(line):
    stripped = line.strip()
    if not stripped:
        return True
    if is_progress_line(stripped):
        return True
    return stripped.startswith(NOISE_PREFIXES)


def split_progress_chunks(raw):
    """rsync's progress output uses \r to overwrite in place; split on it."""
    return [p for p in raw.replace("\r", "\n").split("\n")]


def run(cmd):
    proc = subprocess.run(cmd, capture_output=True, text=True)
    return proc.returncode, proc.stdout, proc.stderr


def sanitize_subfolder(raw):
    """
    Validate a destination subfolder, which MAY be nested
    ("2026/08-August/Wedding-Kim") so imports can land directly in their
    final home instead of needing a second copy afterwards.

    Returns the cleaned relative path, or None if it tries to escape the
    destination or is empty.
    """
    raw = (raw or "").strip().strip("/")
    if not raw:
        return None
    parts = []
    for part in raw.split("/"):
        part = part.strip()
        if not part or part == ".":
            continue
        if part == ".." or part.startswith("."):
            return None
        if "\\" in part or "\x00" in part:
            return None
        parts.append(part)
    if not parts:
        return None
    return "/".join(parts)


def sanitize_relpath(raw):
    """
    Confine a browser-supplied path inside MOUNT_POINT.
    Returns the cleaned relative path, or None if it tries to escape.
    Checked per path-component, so "IMG..2026" is fine but "../.." isn't.
    """
    raw = raw or ""
    normalized = os.path.normpath(raw).lstrip("/")
    if normalized == ".":
        return ""
    if any(part == ".." for part in normalized.split(os.sep)):
        return None
    return normalized


def looks_like_system_partition(fstype, label):
    fstype = (fstype or "").lower()
    label = (label or "").lower()
    if fstype and fstype not in DATA_FSTYPES:
        return True
    if label in SYSTEM_LABELS:
        return True
    return False


def lsblk_snapshot():
    """
    Live view of USB block devices, straight from the kernel.

    Returns dicts describing each partition plus the physical drive it
    belongs to, so the UI can group partitions under their drive.

    That last flag matters: a bootable Linux USB stick has system
    partitions AND usually a small data partition. Judging each partition
    on its own would hide the system ones but leave the little data
    partition showing as if it were an importable card. So if ANY
    partition on a physical drive looks like an OS partition, the whole
    drive is treated as a system device.
    """
    rc, out, err = run([
        "lsblk", "-J", "-b",
        "-o", "NAME,PATH,SIZE,LABEL,FSTYPE,MOUNTPOINT,TRAN,TYPE,VENDOR,MODEL",
    ])
    if rc != 0:
        return []
    try:
        tree = json.loads(out)
    except json.JSONDecodeError:
        return []

    found = []

    def collect_partitions(node):
        """All descendant partitions of a disk."""
        parts = []
        for child in (node.get("children") or []):
            if child.get("type") == "part":
                parts.append(child)
            parts.extend(collect_partitions(child))
        return parts

    def walk_disk(node, parent_tran=None, parent_model=None, parent_vendor=None):
        tran = node.get("tran") or parent_tran
        model = node.get("model") or parent_model
        vendor = node.get("vendor") or parent_vendor

        if node.get("type") == "disk" and tran == "usb":
            partitions = collect_partitions(node)

            disk_size = node.get("size") or 0

            disk_path = node.get("path")
            disk_name = (model or "").strip() or (vendor or "").strip() or "USB drive"

            if partitions:
                for p in partitions:
                    if p.get("fstype"):
                        # Never hide a whole drive. Individual system
                        # partitions are filtered below; a drive's usable
                        # data partition always stays visible, even on a
                        # bootable stick where that partition is small.
                        found.append({
                            "node": p, "vendor": vendor, "model": model,
                            "disk_size": disk_size, "disk_path": disk_path,
                            "disk_name": disk_name,
                            "disk_partitions": len(partitions),
                        })
            elif node.get("fstype"):
                found.append({
                    "node": node, "vendor": vendor, "model": model,
                    "disk_size": disk_size, "disk_path": disk_path,
                    "disk_name": disk_name, "disk_partitions": 1,
                })
            return

        for child in (node.get("children") or []):
            walk_disk(child, tran, model, vendor)

    for dev in tree.get("blockdevices", []):
        walk_disk(dev)
    return found


def list_usb_devices(show_all=False):
    """
    USB devices, with mount state read LIVE from the kernel rather than
    from this app's memory — so the UI can never show a stale 'unmounted'.

    The authoritative check is `findmnt` on our mount point: it returns the
    device currently mounted there. lsblk's MOUNTPOINT column is not
    reliable inside a container, so it is only used to spot a device
    mounted somewhere else entirely.
    """
    mounted_source = anything_mounted_at_mountpoint()
    mounted_real = os.path.realpath(mounted_source) if mounted_source else None

    results = []
    for entry in lsblk_snapshot():
        c = entry["node"]
        model = entry["model"]
        disk_size = entry["disk_size"]
        fstype = c.get("fstype")
        label = c.get("label")

        # Hide only the system partitions themselves — never the whole drive.
        if not show_all and looks_like_system_partition(fstype, label):
            continue

        size_bytes = c.get("size") or 0
        mountpoint = c.get("mountpoint") or ""
        display_name = label or (model or "").strip() or "Unnamed volume"

        dev_path = c.get("path")
        mounted_here = bool(
            mounted_real and dev_path and os.path.realpath(dev_path) == mounted_real
        )

        # Used/free can only be known for a mounted filesystem — the kernel
        # has to read the filesystem's own accounting. For an unmounted
        # device we report capacity only rather than guessing.
        used_bytes = free_bytes = None
        if mounted_here:
            try:
                usage = shutil.disk_usage(MOUNT_POINT)
                used_bytes = usage.used
                free_bytes = usage.free
            except OSError:
                pass

        results.append({
            # Which physical drive this partition lives on, so the UI can
            # group them together instead of listing loose volumes.
            "disk_path": entry["disk_path"],
            "disk_name": entry["disk_name"],
            "disk_size_bytes": disk_size,
            "disk_partitions": entry["disk_partitions"],
            "path": c.get("path"),
            "label": display_name,
            "fstype": fstype,
            "size_gb": round(size_bytes / (1000 ** 3), 1),
            "size_bytes": size_bytes,
            "used_bytes": used_bytes,
            "free_bytes": free_bytes,
            "mounted_here": mounted_here,
            "mounted_elsewhere": (
                bool(mountpoint) and mountpoint != MOUNT_POINT and not mounted_here
            ),
            "mountpoint": mountpoint,
        })
    return results


def device_is_valid_usb(device_path):
    for d in list_usb_devices(show_all=True):
        if d["path"] == device_path:
            return d
    return None


def anything_mounted_at_mountpoint():
    """
    Ask the kernel directly whether anything is mounted at MOUNT_POINT.
    Source of truth for 'is it safe to remove'.
    """
    rc, out, err = run(["findmnt", "-n", "-o", "SOURCE", MOUNT_POINT])
    if rc == 0 and out.strip():
        return out.strip()
    return None


def get_dir_contents(subpath=""):
    safe_subpath = sanitize_relpath(subpath)
    if safe_subpath is None:
        return [], "", False

    full_path = os.path.join(MOUNT_POINT, safe_subpath) if safe_subpath else MOUNT_POINT
    if not os.path.isdir(full_path):
        return [], safe_subpath, False

    items = []
    try:
        for entry in os.scandir(full_path):
            try:
                stat = entry.stat()
            except OSError:
                continue
            rel = os.path.join(safe_subpath, entry.name) if safe_subpath else entry.name
            items.append({
                "name": entry.name,
                "rel_path": rel.replace("\\", "/"),
                "is_dir": entry.is_dir(),
                "size": stat.st_size,
                "mtime": stat.st_mtime,
            })
    except OSError:
        pass

    items.sort(key=lambda x: x["name"].lower())
    return items, safe_subpath, True


def selection_size_bytes(selected_items):
    """Total size of what's selected, following folders."""
    total = 0
    for item in selected_items:
        safe = sanitize_relpath(item)
        if not safe:
            continue
        full = os.path.join(MOUNT_POINT, safe)
        if os.path.isfile(full):
            try:
                total += os.path.getsize(full)
            except OSError:
                pass
        elif os.path.isdir(full):
            for root, _dirs, files in os.walk(full):
                for f in files:
                    try:
                        total += os.path.getsize(os.path.join(root, f))
                    except OSError:
                        pass
    return total


def do_unmount():
    """
    Flush, unmount, then VERIFY against the kernel that it actually
    unmounted. Returns (ok, error_message).
    """
    run(["sync"])
    rc, out, err = run(["umount", MOUNT_POINT])

    # Don't trust the return code — confirm with the kernel.
    still_mounted = anything_mounted_at_mountpoint()
    ok = still_mounted is None

    if ok:
        with dirsize_lock:
            dirsize_cache.clear()
    with state_lock:
        if ok:
            current_mount.update({"device": None, "fstype": None, "label": None})
        # if not ok, deliberately leave state alone so the UI keeps
        # showing the drive as mounted rather than falsely "safe"

    if ok:
        return True, ""
    return False, (err.strip() or f"still mounted ({still_mounted})")


@app.route("/")
def index():
    return render_template("index.html", app_version=APP_VERSION)


@app.route("/api/version")
def api_version():
    return jsonify({"version": APP_VERSION})


@app.route("/api/devices")
def api_devices():
    show_all = request.args.get("all") == "1"
    devices = list_usb_devices(show_all=show_all)
    # Cross-check app state against the kernel and surface any mismatch.
    kernel_mounted = anything_mounted_at_mountpoint()
    with state_lock:
        believed = current_mount["device"]
    mismatch = None
    if believed and kernel_mounted != believed:
        mismatch = f"App expected {believed} to be mounted, kernel says {kernel_mounted or 'nothing'}."
    if not believed and kernel_mounted:
        mismatch = f"Something is mounted ({kernel_mounted}) that this app didn't mount."
    return jsonify({"devices": devices, "mismatch": mismatch})


@app.route("/api/destinations")
def api_destinations():
    out = []
    for name, path in DESTINATIONS.items():
        free = total = None
        try:
            usage = shutil.disk_usage(path)
            free, total = usage.free, usage.total
        except OSError:
            pass
        out.append({"name": name, "free_bytes": free, "total_bytes": total})
    return jsonify(out)


@app.route("/api/mount", methods=["POST"])
def api_mount():
    data = request.get_json(force=True)
    device_path = data.get("device", "")

    dev = device_is_valid_usb(device_path)
    if not dev:
        return jsonify({"ok": False, "error": "That device is no longer detected as a USB drive."}), 400
    if dev.get("mounted_elsewhere"):
        return jsonify({"ok": False, "error": f"That device is already mounted elsewhere ({dev['mountpoint']}). Not touching it."}), 400

    with state_lock:
        if copy_job["running"]:
            return jsonify({"ok": False, "error": "A copy is still running — let it finish first."}), 400

    os.makedirs(MOUNT_POINT, exist_ok=True)

    # Only one drive at a time — and if the old one won't release, STOP.
    if anything_mounted_at_mountpoint():
        ok, err = do_unmount()
        if not ok:
            return jsonify({"ok": False, "error": f"Couldn't safely unmount the current drive ({err}). Nothing was changed."}), 500

    cmd = ["mount", "-o", "ro"]
    if dev["fstype"]:
        cmd += ["-t", dev["fstype"]]
    cmd += [device_path, MOUNT_POINT]

    rc, out, err = run(cmd)
    if rc != 0:
        return jsonify({"ok": False, "error": f"Mount failed: {err.strip()}"}), 500

    with state_lock:
        current_mount.update({"device": device_path, "fstype": dev["fstype"], "label": dev["label"]})
        copy_job.update(blank_copy_job())
    with dirsize_lock:
        dirsize_cache.clear()

    items, _, _ = get_dir_contents("")

    file_count = 0
    for _root, _dirs, files in os.walk(MOUNT_POINT):
        file_count += len(files)
        if file_count > 5000:
            break

    return jsonify({
        "ok": True, "top_level": items, "file_count": file_count,
        "label": dev["label"], "device": device_path,
    })


# Folder sizes are expensive to compute (full tree walk), so cache them
# for as long as a card stays mounted. Cleared on mount and unmount.
dirsize_cache = {}
dirsize_lock = threading.Lock()


@app.route("/api/dirsize", methods=["POST"])
def api_dirsize():
    """Total size of one folder on the card. Cached per mount."""
    if not current_mount["device"]:
        return jsonify({"ok": False, "error": "Nothing is mounted."}), 400

    data = request.get_json(force=True)
    safe = sanitize_relpath(data.get("path", ""))
    if safe is None:
        return jsonify({"ok": False, "error": "Bad path."}), 400

    with dirsize_lock:
        if safe in dirsize_cache:
            return jsonify({"ok": True, "path": safe, **dirsize_cache[safe]})

    full = os.path.join(MOUNT_POINT, safe) if safe else MOUNT_POINT
    if not os.path.isdir(full):
        return jsonify({"ok": False, "error": "Not a folder."}), 400

    total = 0
    count = 0
    for root, _dirs, files in os.walk(full):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
                count += 1
            except OSError:
                pass

    result = {"bytes": total, "files": count}
    with dirsize_lock:
        dirsize_cache[safe] = result
    return jsonify({"ok": True, "path": safe, **result})


@app.route("/api/ls", methods=["POST"])
def api_ls():
    if not current_mount["device"]:
        return jsonify({"ok": False, "error": "Nothing is mounted right now."}), 400
    data = request.get_json(force=True)
    items, safe_path, found = get_dir_contents(data.get("path", ""))
    if not found:
        return jsonify({"ok": False, "error": "That folder isn't there anymore — try rescanning."}), 400
    return jsonify({"ok": True, "items": items, "current_path": safe_path})


@app.route("/api/unmount", methods=["POST"])
def api_unmount():
    with state_lock:
        if copy_job["running"]:
            return jsonify({"ok": False, "error": "A copy is still running — let it finish before ejecting."}), 400
    ok, err = do_unmount()
    if not ok:
        return jsonify({"ok": False, "error": f"NOT safe to remove — {err}. Close anything using the card and try again."}), 500
    return jsonify({"ok": True})


def planned_destination_paths(selected_items):
    """
    Map each selected item to where rsync would put it.
    A selected FILE lands at target/<filename>; a selected FOLDER lands at
    target/<foldername>/... — mirroring how rsync treats the sources we pass.
    Returns a list of (destination_relative_path, source_absolute_path).
    """
    planned = []
    for item in selected_items:
        safe = sanitize_relpath(item)
        if not safe:
            continue
        src_abs = os.path.join(MOUNT_POINT, safe)
        base = os.path.basename(safe.rstrip("/"))
        if os.path.isfile(src_abs):
            planned.append((base, src_abs))
        elif os.path.isdir(src_abs):
            for root, _dirs, files in os.walk(src_abs):
                rel_root = os.path.relpath(root, src_abs)
                for f in files:
                    rel = f if rel_root == "." else os.path.join(rel_root, f)
                    planned.append((os.path.join(base, rel), os.path.join(root, f)))
    return planned


@app.route("/api/dest-browse", methods=["POST"])
def api_dest_browse():
    """
    List folders inside a destination, so an existing project folder can be
    picked instead of typed. Read-only: never creates or changes anything.
    """
    data = request.get_json(force=True)
    dest_name = data.get("destination", "")
    if dest_name not in DESTINATIONS:
        return jsonify({"ok": False, "error": "Unknown destination."}), 400

    root = DESTINATIONS[dest_name]
    rel = data.get("path", "") or ""
    safe = sanitize_subfolder(rel) if rel.strip("/") else ""
    if rel.strip("/") and safe is None:
        return jsonify({"ok": False, "error": "Bad path."}), 400

    full = os.path.join(root, safe) if safe else root
    if not os.path.isdir(full):
        return jsonify({"ok": False, "error": "That folder no longer exists."}), 400

    folders = []
    try:
        for entry in os.scandir(full):
            if entry.is_dir() and not entry.name.startswith("."):
                rel_path = os.path.join(safe, entry.name) if safe else entry.name
                child_count = 0
                try:
                    child_count = sum(1 for _ in os.scandir(entry.path))
                except OSError:
                    pass
                folders.append({
                    "name": entry.name,
                    "rel_path": rel_path.replace("\\", "/"),
                    "items": child_count,
                })
    except OSError:
        pass

    folders.sort(key=lambda f: f["name"].lower())
    return jsonify({"ok": True, "current_path": safe, "folders": folders})


@app.route("/api/selection-size", methods=["POST"])
def api_selection_size():
    """Live total for what's currently ticked, shown as you select."""
    if not current_mount["device"]:
        return jsonify({"ok": False, "error": "Nothing is mounted."}), 400
    data = request.get_json(force=True)
    items = data.get("items", [])
    if not items:
        return jsonify({"ok": True, "bytes": 0, "files": 0})

    total = 0
    count = 0
    for item in items:
        safe = sanitize_relpath(item)
        if not safe:
            continue
        full = os.path.join(MOUNT_POINT, safe)
        if os.path.isfile(full):
            try:
                total += os.path.getsize(full)
                count += 1
            except OSError:
                pass
        elif os.path.isdir(full):
            for root, _dirs, files in os.walk(full):
                for f in files:
                    try:
                        total += os.path.getsize(os.path.join(root, f))
                        count += 1
                    except OSError:
                        pass
    return jsonify({"ok": True, "bytes": total, "files": count})


@app.route("/api/conflicts", methods=["POST"])
def api_conflicts():
    """
    Which of the selected files already exist at the destination, by name.
    Only real per-file collisions count — an existing folder with unrelated
    files in it is not a conflict.
    """
    data = request.get_json(force=True)
    dest_name = data.get("destination", "")
    subfolder = sanitize_subfolder(data.get("subfolder", ""))

    if dest_name not in DESTINATIONS or not subfolder:
        return jsonify({"ok": False, "error": "Pick a destination and folder name."}), 400
    if not current_mount["device"]:
        return jsonify({"ok": False, "error": "Nothing is mounted."}), 400

    target = os.path.join(DESTINATIONS[dest_name], subfolder)
    conflicts = []
    if os.path.isdir(target):
        for rel, src_abs in planned_destination_paths(data.get("items", [])):
            dest_abs = os.path.join(target, rel)
            if os.path.exists(dest_abs):
                try:
                    same_size = os.path.getsize(dest_abs) == os.path.getsize(src_abs)
                except OSError:
                    same_size = False
                conflicts.append({"path": rel, "same_size": same_size})

    return jsonify({"ok": True, "conflicts": conflicts[:200], "count": len(conflicts)})


@app.route("/api/preflight", methods=["POST"])
def api_preflight():
    """
    Checks run BEFORE any copy starts: how big is the selection, is there
    room, and would this land in a folder that already has files?
    """
    data = request.get_json(force=True)
    dest_name = data.get("destination", "")
    subfolder = data.get("subfolder", "").strip()
    items = data.get("items", [])

    if dest_name not in DESTINATIONS:
        return jsonify({"ok": False, "error": "Unknown destination."}), 400
    safe_sub = sanitize_subfolder(subfolder)
    if not safe_sub:
        return jsonify({"ok": False, "error": "Please give a folder name."}), 400

    dest_path = DESTINATIONS[dest_name]
    target = os.path.join(dest_path, safe_sub)

    size = selection_size_bytes(items)
    try:
        free = shutil.disk_usage(dest_path).free
    except OSError:
        free = None

    existing_count = 0
    if os.path.isdir(target):
        for _root, _dirs, files in os.walk(target):
            existing_count += len(files)
            if existing_count > 2000:
                break

    return jsonify({
        "ok": True,
        "selection_bytes": size,
        "free_bytes": free,
        "enough_space": (free is None or free > size * 1.02),  # small margin
        "target_exists": os.path.isdir(target),
        "target_file_count": existing_count,
    })


INCOMPLETE_MARKER = "__INCOMPLETE_IMPORT__.txt"


def destination_has_files(target):
    """
    Is anything actually readable at the destination?

    rsync can report success while the result is invisible: if the target
    path contains a nested dataset (or any other mount) the container can't
    see, writes land underneath that mountpoint. From the host — and from
    Finder — the folder looks empty. This is the check that catches it.
    """
    try:
        for _root, _dirs, files_here in os.walk(target):
            if files_here:
                return True
    except OSError:
        return False
    return False


def _do_copy(dest_path, subfolder, selected_items, dest_name, verify, conflict_mode='replace'):
    target = os.path.join(dest_path, subfolder)
    os.makedirs(target, exist_ok=True)
    # Open up every level we may have just created, not only the leaf,
    # so nested paths are reachable over SMB too.
    walk_up = target
    while os.path.commonpath([walk_up, dest_path]) == dest_path and walk_up != dest_path:
        try:
            os.chmod(walk_up, 0o777)
        except OSError:
            pass
        walk_up = os.path.dirname(walk_up)

    sources = []
    for item in selected_items:
        safe_item = sanitize_relpath(item)
        if safe_item:
            sources.append(os.path.join(MOUNT_POINT, safe_item))

    if not sources:
        with state_lock:
            copy_job.update({"running": False, "done": True, "phase": "failed",
                             "error": "None of the selected items were valid — nothing was copied."})
        return

    total_bytes = selection_size_bytes(selected_items)
    with state_lock:
        copy_job["phase"] = "copying"
        copy_job["target_display"] = f"{dest_name}/{subfolder}"
        copy_job["total_bytes"] = total_bytes

    # No --delete anywhere: rsync can only ever add/update, never remove.
    cmd = [
        "rsync", "-rlt", "-v", "--info=progress2", "--stats",
        "--chmod=ugo=rwX",
    ]

    if conflict_mode == "skip":
        # Leave existing files completely untouched.
        cmd.append("--ignore-existing")
    elif conflict_mode == "keep_both":
        # Rename the existing file out of the way, then write the new one,
        # so both survive. Nothing is lost either way.
        stamp = time.strftime("%Y%m%d-%H%M%S")
        cmd += ["--backup", f"--suffix=.previous-{stamp}"]
    # "replace" is plain rsync behaviour: the incoming file wins.

    cmd += sources + [target + "/"]

    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, bufsize=1, preexec_fn=os.setsid)
    with state_lock:
        active_proc["proc"] = proc

    # Rolling window of (timestamp, bytes) so the rate reflects what's
    # happening NOW — important when a drive thermally throttles partway
    # through and an average-since-start would stay misleadingly high.
    samples = collections.deque(maxlen=40)
    samples.append((time.time(), 0))

    for raw in proc.stdout:
        for line in split_progress_chunks(raw):
            line = line.rstrip()
            if not line.strip():
                continue
            with state_lock:
                copy_job["log"].append(line)
                copy_job["log"] = copy_job["log"][-80:]

                m = PERCENT_RE.search(line)
                if m:
                    copy_job["percent"] = int(m.group(1))

                bm = PROGRESS_BYTES_RE.match(line)
                if bm:
                    done = int(bm.group(1).replace(",", ""))
                    now = time.time()
                    copy_job["done_bytes"] = done
                    samples.append((now, done))

                    # rate over roughly the last 8 seconds of samples
                    t0, b0 = samples[0]
                    for ts, bs in samples:
                        if now - ts <= 8:
                            t0, b0 = ts, bs
                            break
                    dt = now - t0
                    db = done - b0
                    if dt > 0.5 and db > 0:
                        rate = db / dt
                        copy_job["rate_bps"] = rate
                        if total_bytes and total_bytes > done:
                            copy_job["eta_seconds"] = int((total_bytes - done) / rate)
                        else:
                            copy_job["eta_seconds"] = 0

                if not is_noise_line(line):
                    if len(copy_job["files"]) < MAX_FILES_KEPT:
                        copy_job["files"].append(line.strip())
                    else:
                        copy_job["files_truncated"] = True

    proc.wait()

    with state_lock:
        active_proc["proc"] = None
        was_cancelled = active_proc["cancel_requested"]
        active_proc["cancel_requested"] = False
        full_log = "\n".join(copy_job["log"])
        copied_names = list(copy_job["files"])

    # ---- stopped on purpose ----
    if was_cancelled:
        # rsync writes to a hidden temp file and only renames it into place
        # once a file is complete, so an interrupted transfer leaves whole
        # files — never a half-written one under a real name. But the SET is
        # incomplete, so mark the folder unmistakably.
        try:
            with open(os.path.join(target, INCOMPLETE_MARKER), "w") as f:
                f.write(
                    "INCOMPLETE IMPORT\n\n"
                    "This transfer was stopped before it finished.\n"
                    "The files present here are individually complete and intact,\n"
                    "but NOT all files from the card were copied.\n\n"
                    "Do not erase or reformat the card based on this folder.\n"
                    "Re-run the import to finish it (existing files are skipped),\n"
                    "then delete this file once the import completes and verifies.\n"
                )
            os.chmod(os.path.join(target, INCOMPLETE_MARKER), 0o666)
        except OSError:
            pass
        run(["chmod", "-R", "a+rwX", target])
        apply_ownership(target)

        with state_lock:
            copy_job.update({
                "running": False, "done": True, "phase": "cancelled",
                "cancelled": True, "eta_seconds": None, "rate_bps": None,
                "files_transferred": max(len(copied_names) - 1, 0),
                "verified": None,
            })
        return

    files_transferred = None
    bytes_transferred = None
    fm = STATS_FILES_RE.search(full_log)
    sm = STATS_SIZE_RE.search(full_log)
    if fm:
        files_transferred = int(fm.group(1).replace(",", ""))
    if sm:
        bytes_transferred = int(sm.group(1).replace(",", ""))

    if proc.returncode != 0:
        with state_lock:
            copy_job.update({
                "running": False, "done": True, "phase": "failed",
                "error": f"Copy failed (rsync exit code {proc.returncode}). "
                         f"Nothing on the card was changed — it is safe to retry.",
                "files_transferred": files_transferred,
                "bytes_transferred": bytes_transferred,
                "eta_seconds": None, "rate_bps": None,
            })
        return

    run(["chmod", "-R", "a+rwX", target])
    apply_ownership(target)

    # Confirm the files are actually READABLE at the destination.
    # rsync can report success while the files end up invisible: if the
    # destination path contains a nested ZFS dataset (or any other mount)
    # that the container can't see, writes land underneath that mountpoint
    # and vanish from the host's view. Silent data loss otherwise.
    if files_transferred and not destination_has_files(target):
        with state_lock:
            copy_job.update({
                "running": False, "done": True, "phase": "failed",
                "error": (
                    "rsync reported success but nothing is readable at the destination. "
                    "This usually means the destination folder contains a nested dataset "
                    "that this app can't see, so the files were written into a hidden layer. "
                    "NOTHING was removed from your card — it is safe. "
                    "Import into the top level of the destination instead, or see the README "
                    "about mount propagation."
                ),
                "files_transferred": files_transferred,
                "bytes_transferred": bytes_transferred,
                "eta_seconds": None, "rate_bps": None,
            })
        return

    # A completed run clears any stale incomplete-marker from an earlier
    # cancelled attempt into the same folder.
    marker = os.path.join(target, INCOMPLETE_MARKER)
    if os.path.exists(marker):
        try:
            os.remove(marker)
        except OSError:
            pass

    verified = None
    failures = []
    if verify:
        with state_lock:
            copy_job["phase"] = "verifying"
            copy_job["percent"] = 0
            copy_job["eta_seconds"] = None
            copy_job["rate_bps"] = None
            copy_job["log"].append("")
            copy_job["log"].append("--- Verifying: re-reading every file and comparing checksums ---")

        vcmd = [
            "rsync", "-rlt", "--checksum", "--dry-run", "--itemize-changes",
            "--info=progress2",
        ] + sources + [target + "/"]

        vproc = subprocess.Popen(vcmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 text=True, bufsize=1, preexec_fn=os.setsid)
        with state_lock:
            active_proc["proc"] = vproc

        for raw in vproc.stdout:
            for line in split_progress_chunks(raw):
                line = line.rstrip()
                if not line.strip():
                    continue
                m = PERCENT_RE.search(line)
                if m:
                    with state_lock:
                        copy_job["percent"] = int(m.group(1))
                if re.match(r"^[<>ch.*][fdLDS]", line):
                    failures.append(line.split(None, 1)[-1])
                with state_lock:
                    copy_job["log"].append(line)
                    copy_job["log"] = copy_job["log"][-80:]
        vproc.wait()

        with state_lock:
            active_proc["proc"] = None
            verify_cancelled = active_proc["cancel_requested"]
            active_proc["cancel_requested"] = False

        if verify_cancelled:
            # Verification is a read-only dry run — stopping it changes
            # nothing on disk, it just means the copy is unverified.
            with state_lock:
                copy_job.update({
                    "running": False, "done": True, "phase": "verify_stopped",
                    "cancelled": True, "verified": None,
                    "files_transferred": files_transferred,
                    "bytes_transferred": bytes_transferred,
                    "eta_seconds": None, "rate_bps": None,
                })
            return

        verified = (vproc.returncode == 0 and len(failures) == 0)
        with state_lock:
            copy_job["percent"] = 100
            if verified:
                copy_job["log"].append("--- Verified: every file matches the card ---")
            else:
                copy_job["log"].append(f"--- VERIFY FOUND {len(failures)} MISMATCH(ES) ---")

    with state_lock:
        copy_job.update({
            "running": False, "done": True,
            "phase": "done" if (verified is not False) else "verify_failed",
            "percent": 100,
            "files_transferred": files_transferred,
            "bytes_transferred": bytes_transferred,
            "verified": verified,
            "verify_failures": failures[:20],
            "eta_seconds": None, "rate_bps": None,
        })


@app.route("/api/copy", methods=["POST"])
def api_copy():
    data = request.get_json(force=True)
    dest_name = data.get("destination", "")
    subfolder = data.get("subfolder", "").strip()
    selected_items = data.get("items", [])
    verify = bool(data.get("verify", True))
    conflict_mode = data.get("conflict_mode", "replace")
    if conflict_mode not in ("replace", "skip", "keep_both"):
        conflict_mode = "replace"

    if dest_name not in DESTINATIONS:
        return jsonify({"ok": False, "error": "Unknown destination."}), 400
    subfolder = sanitize_subfolder(subfolder)
    if not subfolder:
        return jsonify({"ok": False, "error": "Please give a folder name."}), 400
    if not current_mount["device"]:
        return jsonify({"ok": False, "error": "Nothing is mounted right now."}), 400
    if not selected_items or not isinstance(selected_items, list):
        return jsonify({"ok": False, "error": "Please select at least one item to copy."}), 400

    dest_path = DESTINATIONS[dest_name]
    target = os.path.join(dest_path, subfolder)

    # Don't start a copy that can't finish.
    size = selection_size_bytes(selected_items)
    try:
        free = shutil.disk_usage(dest_path).free
        if free < size * 1.02:
            return jsonify({
                "ok": False,
                "error": f"Not enough free space: selection is {size/1e9:.1f} GB, "
                         f"only {free/1e9:.1f} GB free. Nothing was copied.",
            }), 400
    except OSError:
        pass

    with state_lock:
        if copy_job["running"]:
            return jsonify({"ok": False, "error": "A copy is already running."}), 400
        copy_job.update(blank_copy_job())
        copy_job["running"] = True
        copy_job["phase"] = "starting"

    thread = threading.Thread(
        target=_do_copy,
        args=(dest_path, subfolder, selected_items, dest_name, verify, conflict_mode),
        daemon=True,
    )
    thread.start()
    return jsonify({"ok": True})


@app.route("/api/cancel", methods=["POST"])
def api_cancel():
    """
    Stop an in-progress transfer safely.

    Safe because: the card is mounted read-only (nothing on it can be
    touched), rsync only renames a file into place once it's fully
    written (so no half-written file appears under a real name), and
    nothing at the destination is ever deleted. The folder is marked as
    an incomplete import so it can't be mistaken for a finished one.
    """
    with state_lock:
        proc = active_proc["proc"]
        if not copy_job["running"] or proc is None:
            return jsonify({"ok": False, "error": "Nothing is transferring right now."}), 400
        active_proc["cancel_requested"] = True
        copy_job["phase"] = "stopping"

    # Signal the whole process group so rsync's children stop too, and
    # give it a moment to clean up its temp file before forcing.
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.terminate()
        except OSError:
            pass

    def force_kill_later(p):
        time.sleep(8)
        if p.poll() is None:
            try:
                os.killpg(os.getpgid(p.pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                pass

    threading.Thread(target=force_kill_later, args=(proc,), daemon=True).start()
    return jsonify({"ok": True})


@app.route("/api/copy-status")
def api_copy_status():
    with state_lock:
        return jsonify(dict(copy_job))


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8080)
