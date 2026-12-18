#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
# Copyright (C) 2026 Alwin Antreich / croit GmbH
"""
pve_storage_report.py — Report on guest storage in a Proxmox VE cluster: usage, snapshots and orphaned disks.

Read-only. Run as root on any node, from a file.

Commands
--------
  usage           One row per guest: provisioned disk size, the space used
                  without snapshots (current) and with them (total).
  snapshots       Every VM and container snapshot, oldest first, with its size,
                  age, RAM state, description and resource pool owner, and
                  orphaned snapshots.
  orphaned-disks  Disk volumes no guest config references, with the rescan
                  call that adds them to the config as unused disks.

Usage
-----
  python3 pve_storage_report.py usage                      # all storages
  python3 pve_storage_report.py usage --storage ceph-vm --storage local-zfs
  python3 pve_storage_report.py usage --sort snapshots_size     # most snapshot space first
  python3 pve_storage_report.py snapshots                  # all storages
  python3 pve_storage_report.py snapshots --storage local-zfs
  python3 pve_storage_report.py snapshots --min-age 30 --csv
  python3 pve_storage_report.py snapshots --max-age 7      # taken last week
  python3 pve_storage_report.py orphaned-disks             # all storages
  python3 pve_storage_report.py orphaned-disks --storage local-zfs --csv
  python3 pve_storage_report.py <command> -h               # options of a command

Exit codes
----------
  0  Success
  1  A storage, node, pvesh or Ceph call failed; the report may be incomplete
  2  Invalid CLI arguments, or no command given

What the sizes mean, and how each storage type is read:
https://github.com/croit/Toybox/blob/main/docs/pve_storage_report.md

Written by Alwin Antreich / croit GmbH, with Claude AI assistance.

Licence: GPL-2.0-only — see the LICENSE file in this repository.
         This program is free software; you can redistribute it and/or
         modify it under the terms of the GNU General Public License
         version 2 as published by the Free Software Foundation.
         It comes with ABSOLUTELY NO WARRANTY.
"""
from __future__ import annotations

import argparse
import bisect
import csv
import array
import json
import os
import re
import shlex
import socket
import struct
import subprocess
import sys
import threading
import time
import warnings
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any, Callable, Dict

VOL_RE = re.compile(r"^(?:vm|base|subvol|basevol)-(\d+)-(disk|state|cloudinit)")
STATE_RE = re.compile(r"^vm-\d+-state-(.+?)(?:\.(?:raw|qcow2))?$")
LVM_SNAP_RE = re.compile(r"^snap_((?:vm|base)-\d+-disk-\d+)_(.+)$")
TEMPLATE_SNAP = "__base__"  # protected snapshot of a template's base volume
REPLICATION_PREFIX = "__replicate_"  # ZFS storage replication, by design not in the config
HIBERNATE_PREFIX = "suspend-"  # vm-<id>-state-suspend-<date> of a hibernated VM
CTRL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
CSV_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")
ORPHAN_SNAP = "ORPHANED: snapshot on {storage} not in the guest config"
ORPHAN_STATE = "ORPHANED: RAM state volume without a snapshot"
REPLICATION_NOTE = "storage replication snapshot"

EXACT, LOWER, UPPER, ESTIMATE = "exact", "lower bound", "upper bound", "estimate"
SHARED_TYPES = {"rbd", "nfs", "cifs"}  # read once, on one node
FILE_TYPES = {"dir", "nfs", "cifs"}

PVESH_TIMEOUT = 120  # seconds per pvesh call
PVESH_WORKERS = 8  # parallel pvesh calls; each one starts a Perl process
CMD_TIMEOUT = 600  # seconds per storage command (btrfs du, rbd scans are slow)
NODE_TIMEOUT = 3600  # seconds for all storages of one remote node
CEPH_TIMEOUTS = {
    "client_mount_timeout": "30",
    "rados_mon_op_timeout": "30",
    "rados_osd_op_timeout": "120",
}

SNAP_COLS = ["age_days", "date", "vmid", "type", "name", "node", "pool", "owner",
             "snapshot", "size", "basis", "ram", "description"]
USAGE_COLS = ["vmid", "type", "name", "node", "pool", "owner", "disks", "provisioned",
              "current", "snapshots", "orphans", "oldest_snapshot_days", "snapshots_size",
              "total",
              "basis"]
ORPHAN_COLS = ["node", "storage", "volume", "vmid", "guest", "guest_node", "size",
               "used", "action"]
SIZE_COLS = {"size", "used", "provisioned", "current", "snapshots_size", "total"}

Record = Dict[str, Any]
PVE_NODES = "/etc/pve/nodes"  # guest configs of every node, through pmxcfs
UNREAD: list[str] = []  # volumes a reader skipped; the report is incomplete
WARN_CTX = threading.local()  # .node: the node a storage read runs on


class ReportError(Exception):
    """A failure that ends the report, with a message for the operator."""


def warn(msg: str) -> None:
    # Volume, image and backing file names come from the storage, not from us
    node = getattr(WARN_CTX, "node", None)
    print(f"Warning: {node + ': ' if node else ''}{CTRL_RE.sub('', msg)}", file=sys.stderr)


def run(cmd: list[str], timeout: int = CMD_TIMEOUT) -> str:
    return subprocess.run(cmd, check=True, capture_output=True, text=True,
                          stdin=subprocess.DEVNULL, timeout=timeout).stdout


def pvesh(path: str, *args: str) -> Any:
    out = run(["pvesh", "get", path, *args, "--output-format", "json"], PVESH_TIMEOUT)
    return json.loads(out) if out.strip() else None


def clean(text: Any) -> str:
    """One line, no control characters: guest-supplied text reaches root's terminal."""
    lines = (CTRL_RE.sub("", line).strip() for line in str(text or "").splitlines())
    return " / ".join(line for line in lines if line)


def describe(e: BaseException) -> str:
    if isinstance(e, subprocess.CalledProcessError):
        err = (e.stderr or "").strip().splitlines()
        return f"{' '.join(e.cmd)}: {err[-1] if err else f'exit status {e.returncode}'}"
    if isinstance(e, subprocess.TimeoutExpired):
        return f"{' '.join(e.cmd)}: timed out after {e.timeout}s"
    return str(e)


# Records, the common shape every storage reader produces:
#   snap:  one snapshot of one volume; bytes None when it cannot be measured
#   disk:  one volume's current space and space held by its snapshots
#   state: one RAM state volume
#   pool:  an LVM-thin pool's estimate of the space held by snapshots

def snap_rec(vmid: int, name: str, size: int | None, epoch: int | None,
             storage: str, basis: str = EXACT) -> Record:
    return {"t": "snap", "vmid": vmid, "name": name, "bytes": size,
            "epoch": epoch, "storage": storage, "basis": basis}


def disk_rec(vmid: int, current: int | None, held: int | None, total: int | None = None,
             basis: str = EXACT, pool: str | None = None) -> Record:
    return {"t": "disk", "vmid": vmid, "current": current, "held": held,
            "total": total, "basis": basis, "pool": pool}


def state_rec(vmid: int, suffix: str, size: int | None) -> Record:
    return {"t": "state", "vmid": vmid, "suffix": suffix, "bytes": size}


def vol_id(name: str) -> tuple[int, str] | None:
    m = VOL_RE.match(name)
    return (int(m.group(1)), m.group(2)) if m else None


def state_suffix(name: str) -> str:
    m = STATE_RE.match(name)
    return m.group(1) if m else name


# --- rbd ---------------------------------------------------------------------

def snap_epoch(image: Any, snap_id: int) -> int:
    with warnings.catch_warnings():
        # Bindings up to at least Ceph 19.2 call the deprecated utcfromtimestamp()
        warnings.simplefilter("ignore", DeprecationWarning)
        stamp = image.get_snap_timestamp(snap_id)
    if stamp.tzinfo is None:  # those also return naive UTC, not local time
        stamp = stamp.replace(tzinfo=timezone.utc)
    return int(stamp.timestamp())


class RbdReader:
    """Reads RBD storages through librbd, one connection per storage.

    librbd rather than the rbd CLI: `rbd diff` always counts a linked clone's
    parent data; diff_iterate with include_parent=False counts only the
    clone's own objects, as `rbd du` does.
    """

    def __init__(self) -> None:
        try:
            import rados
            import rbd
        except ImportError as e:
            raise ReportError(f"{e}: rbd storages need python3-rados and python3-rbd "
                              "(part of ceph-common)") from e
        self.rados, self.rbd = rados, rbd
        self.seen: dict[tuple[str, str, str], str] = {}  # pool -> storage read through

    @staticmethod
    def connect_args(sid: str, cfg: dict[str, Any]) -> tuple[str, dict[str, str], str]:
        """Mirror PVE::CephConfig::ceph_connect_option for an RBD storage."""
        conf = dict(CEPH_TIMEOUTS)
        keyring = f"/etc/pve/priv/ceph/{sid}.keyring"
        if os.path.exists(keyring):
            conf["keyring"] = keyring
        if "monhost" in cfg:  # external cluster
            custom = f"/etc/pve/priv/ceph/{sid}.conf"
            conffile = custom if os.path.exists(custom) else ""  # "" = Ceph's default search
            conf["mon_host"] = re.sub(r"[ ;,]+", ",", cfg["monhost"].strip())
        else:  # pveceph-managed: the cluster's own ceph.conf, which names the keyring
            conffile = "/etc/pve/ceph.conf"
        return conffile, conf, cfg.get("username", "admin")

    def read(self, sid: str, cfg: dict[str, Any], need_current: bool) -> list[Record]:
        conffile, conf, user = self.connect_args(sid, cfg)
        pool, ns = cfg.get("pool", "rbd"), cfg.get("namespace", "")
        cluster = self.rados.Rados(rados_id=user, conffile=conffile, conf=conf)
        recs: list[Record] = []
        no_fast_diff: list[str] = []
        try:
            cluster.connect()
            key = (cluster.get_fsid(), pool, ns)
            if key in self.seen:
                warn(f"{sid}: same pool as {self.seen[key]}, skipped")
                return []
            self.seen[key] = sid
            ioctx = cluster.open_ioctx(pool)
            try:
                ioctx.set_namespace(ns)
                for name in self.rbd.RBD().list(ioctx):
                    recs += self._image(sid, ioctx, name, need_current, no_fast_diff)
            finally:
                ioctx.close()
        except (self.rados.Error, self.rbd.Error) as e:
            raise ReportError(f"pool {pool}, namespace {ns!r}: {e}") from e
        finally:
            cluster.shutdown()
        if no_fast_diff:
            warn(f"storage {sid}: {len(no_fast_diff)} image(s) without fast-diff were "
                 f"scanned object by object: {', '.join(no_fast_diff)}")
        return recs

    @staticmethod
    def _allocated(image: Any, from_snap: str | None) -> int:
        size = 0

        def count(_offset: int, length: int, exists: bool) -> None:
            nonlocal size
            if exists:
                size += length

        image.diff_iterate(0, image.size(), from_snap, count,
                           include_parent=False, whole_object=True)
        return size

    def _image(self, sid: str, ioctx: Any, name: str, need_current: bool,
               no_fast_diff: list[str]) -> list[Record]:
        ident = vol_id(name)
        if not ident:
            return []
        vmid, kind = ident
        rbd = self.rbd
        recs: list[Record] = []
        try:
            with rbd.Image(ioctx, name, read_only=True) as image:
                if not image.features() & rbd.RBD_FEATURE_FAST_DIFF:
                    no_fast_diff.append(name)
                user_ns = getattr(rbd, "RBD_SNAP_NAMESPACE_TYPE_USER", 0)
                snaps = sorted((s for s in image.list_snaps()
                                if s.get("namespace", user_ns) == user_ns),
                               key=lambda s: s["id"])
                # Same intervals as `rbd du`: each snapshot holds what changed
                # since the one before it, the head what changed since the last.
                prev, total = None, 0
                for s in snaps:
                    image.set_snap(s["name"])
                    used = self._allocated(image, prev)
                    total += used
                    recs.append(snap_rec(vmid, s["name"], used,
                                         snap_epoch(image, s["id"]), sid))
                    prev = s["name"]
                image.set_snap(None)
                head = self._allocated(image, prev)
                total += head
                if kind == "state":
                    recs.append(state_rec(vmid, state_suffix(name), head))
                elif need_current:
                    current = self._allocated(image, None) if snaps else head
                    recs.append(disk_rec(vmid, current, max(total - current, 0)))
        except rbd.ImageNotFound:
            warn(f"storage {sid}: image {name} vanished during the scan, skipped")
        return recs


# --- zfspool -----------------------------------------------------------------

def read_zfs(sid: str, cfg: dict[str, Any], _need_current: bool) -> list[Record]:
    out = run(["zfs", "list", "-H", "-p", "-r", "-t", "filesystem,volume,snapshot",
               "-o", "name,type,used,usedbysnapshots,usedbydataset,creation", cfg["pool"]])
    recs: list[Record] = []
    for line in out.splitlines():
        name, typ, used, by_snaps, by_data, creation = line.split("\t")
        dataset, _, snap = name.partition("@")
        parent, _, leaf = dataset.rpartition("/")
        if parent != cfg["pool"]:  # deeper datasets belong to another storage
            continue
        ident = vol_id(leaf)
        if not ident:
            continue
        vmid, kind = ident
        if typ == "snapshot":
            recs.append(snap_rec(vmid, snap, int(used), int(creation), sid))
        elif kind == "state":
            recs.append(state_rec(vmid, state_suffix(leaf), int(by_data)))
        else:
            recs.append(disk_rec(vmid, int(by_data), int(by_snaps)))
    return recs


# --- lvmthin -----------------------------------------------------------------

def read_lvmthin(sid: str, cfg: dict[str, Any], _need_current: bool) -> list[Record]:
    vg, pool = cfg["vgname"], cfg["thinpool"]
    out = run(["lvs", "--noheadings", "--nosuffix", "--units", "b", "--separator", "|",
               "--config", 'report/time_format="%s"',
               "-o", "lv_name,lv_attr,lv_size,data_percent,pool_lv,lv_time", vg])
    rows = [line.strip().split("|") for line in out.splitlines() if line.strip()]
    pool_used = None
    volumes = []  # (name, mapped bytes or None when inactive)
    snaps: dict[str, list[tuple[str, int]]] = defaultdict(list)  # volume -> (snap, epoch)
    for name, attr, size, pct, pool_lv, lv_time in rows:
        if name == pool:
            pool_used = int(float(pct) / 100 * int(size)) if pct else None
            continue
        if pool_lv != pool:
            continue
        m = LVM_SNAP_RE.match(name)
        if m:
            snaps[m.group(1)].append((m.group(2), int(lv_time)))
            continue
        active = len(attr) > 4 and attr[4] == "a"
        volumes.append((name, int(float(pct) / 100 * int(size)) if active and pct else None))

    label = f"{socket.gethostname()}: {sid}"
    recs: list[Record] = []
    for vol, snap_list in snaps.items():
        vmid = int(vol.split("-")[1])
        recs += [snap_rec(vmid, s, None, epoch, sid) for s, epoch in snap_list]
    for name, mapped in volumes:
        ident = vol_id(name)
        if not ident:
            continue
        vmid, kind = ident
        if kind == "state":
            recs.append(state_rec(vmid, state_suffix(name), mapped))
        else:
            recs.append(disk_rec(vmid, mapped, None if name in snaps or mapped is None else 0,
                                 pool=label if name in snaps else None))
            if mapped is None:
                # an inactive thin volume shows no usage, and activating it is a change
                recs[-1]["inactive"] = sid

    inactive = sum(1 for _, mapped in volumes if mapped is None)
    if snaps:
        vmids = sorted({int(v.split("-")[1]) for v in snaps})
        held = None
        if not inactive and pool_used is not None:
            held = max(pool_used - sum(m for _, m in volumes if m is not None), 0)
        recs.append({"t": "pool", "label": label, "vmids": vmids, "held": held,
                     "inactive": inactive})
    return recs


# --- btrfs -------------------------------------------------------------------

def read_btrfs(sid: str, cfg: dict[str, Any], _need_current: bool) -> list[Record]:
    base = os.path.join(cfg["path"], "images")
    if not os.path.isdir(base):
        return []
    subvols = []  # (vmid, name, path)
    for vmid_dir in sorted(os.listdir(base)):
        if not os.path.isdir(os.path.join(base, vmid_dir)):
            continue  # not a guest's folder; Proxmox VE ignores it too
        for name in sorted(os.listdir(os.path.join(base, vmid_dir))):
            path = os.path.join(base, vmid_dir, name)
            if os.path.isdir(path) and vol_id(name.split("@")[0]):
                subvols.append((name, path))
    if not subvols:
        return []
    usage = {}  # path -> (total, exclusive)
    out = run(["btrfs", "filesystem", "du", "-s", "--raw", *[p for _, p in subvols]])
    for line in out.splitlines()[1:]:
        total, excl, _shared, path = line.split(None, 3)
        usage[path] = (int(total), int(excl))
    created = {}  # snapshot subvolume name -> epoch
    for line in run(["btrfs", "subvolume", "list", "-s", cfg["path"]]).splitlines():
        m = re.search(r" otime (\S+ \S+) path (.+)$", line)
        if m:
            stamp = time.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")  # node local time
            created[os.path.basename(m.group(2))] = int(time.mktime(stamp))

    recs: list[Record] = []
    held: dict[str, int] = defaultdict(int)
    has_snaps: set[str] = set()
    for name, path in subvols:
        vol, _, snap = name.partition("@")
        if snap:
            vmid = vol_id(vol)[0]  # type: ignore[index]
            excl = usage[path][1]
            recs.append(snap_rec(vmid, snap, excl, created.get(name), sid))
            held[vol] += excl
            has_snaps.add(vol)
    for name, path in subvols:
        if "@" in name:
            continue
        vmid, kind = vol_id(name)  # type: ignore[misc]
        total = usage[path][0]
        if kind == "state":
            recs.append(state_rec(vmid, state_suffix(name), total))
        else:
            recs.append(disk_rec(vmid, total, held[name],
                                 basis=LOWER if name in has_snaps else EXACT))
    return recs


# --- dir, nfs, cifs ----------------------------------------------------------

QCOW2_MAGIC = b"QFI\xfb"
QCOW2_OFFSET_MASK = 0x00FFFFFFFFFFFE00  # host offset bits of L1 and L2 entries
QCOW2_COMPRESSED = 1 << 62  # L2 entry of a compressed cluster
# Bytes without the compressed bit in an L2 entry's first (big-endian) byte
QCOW2_NOT_COMPRESSED = bytes(b for b in range(256) if not b & (QCOW2_COMPRESSED >> 56))
QCOW2_CORRUPT, QCOW2_EXTERNAL_DATA, QCOW2_EXTENDED_L2 = 1 << 1, 1 << 2, 1 << 4

CHAIN_FILE_RE = re.compile(r"^snap-(.+)-((?:vm|base)-\d+-disk-\d+\.qcow2)$")
Ranges = list  # sorted, non-overlapping [start, end) guest byte ranges


def data_extents(fd: int) -> tuple[list[int], list[int]]:
    """Start and end offsets of the ranges of a file that hold data, not holes."""
    starts: list[int] = []
    ends: list[int] = []
    pos, size = 0, os.fstat(fd).st_size
    while pos < size:
        try:
            start = os.lseek(fd, pos, os.SEEK_DATA)
        except OSError:  # ENXIO: only a hole is left
            break
        end = os.lseek(fd, start, os.SEEK_HOLE)
        starts.append(start)
        ends.append(end)
        pos = end
    return starts, ends


def add_range(ranges: Ranges, start: int, end: int) -> None:
    """Append a range, given in ascending order, merging it with the last one."""
    if ranges and ranges[-1][1] >= start:
        ranges[-1][1] = max(ranges[-1][1], end)
    else:
        ranges.append([start, end])


def ranges_len(ranges: Ranges) -> int:
    return sum(end - start for start, end in ranges)


def ranges_op(a: Ranges, b: Ranges, keep: Callable[[bool, bool], bool]) -> Ranges:
    """Combine two range lists: keep decides from (in a, in b) for every piece."""
    cuts = sorted({p for r in a + b for p in r})
    out: Ranges = []
    i = j = 0
    for start, end in zip(cuts, cuts[1:]):
        while i < len(a) and a[i][1] <= start:
            i += 1
        while j < len(b) and b[j][1] <= start:
            j += 1
        in_a = i < len(a) and a[i][0] <= start
        in_b = j < len(b) and b[j][0] <= start
        if keep(in_a, in_b):
            add_range(out, start, end)
    return out


class Qcow2:
    """Read-only view of a qcow2 image's metadata.

    qemu-img reports no disk space per snapshot (its VM_SIZE is saved RAM),
    so the cluster tables are read directly. Data counts only where the file
    holds data: Proxmox VE preallocates qcow2 metadata, which gives clusters
    an address in a sparse file before anything is written to them.

    The image may belong to a running guest, so reading it must not change
    or cost anything: no access time is written (O_NOATIME, where the
    filesystem honours it), no readahead pulls in more than the tables, and
    the pages read are dropped from the page cache again on close.
    """

    def __init__(self, path: str) -> None:
        try:
            self.fd = os.open(path, os.O_RDONLY | os.O_NOATIME)
        except PermissionError:  # O_NOATIME needs the file's owner or CAP_FOWNER
            self.fd = os.open(path, os.O_RDONLY)
        self.read_ranges: list[tuple[int, int]] = []
        try:
            os.posix_fadvise(self.fd, 0, 0, os.POSIX_FADV_RANDOM)
            self._starts, self._ends = data_extents(self.fd)
            # A sparse file reported as data from start to end: the filesystem
            # does not report holes (NFS before 4.2), so preallocated clusters
            # count as data and every figure is an upper bound.
            st = os.fstat(self.fd)
            self.no_holes = (self._starts == [0] and self._ends == [st.st_size]
                             and st.st_blocks * 512 < st.st_size)
            hdr = self.read(0, 80)
            if hdr[:4] != QCOW2_MAGIC:
                raise ValueError("not a qcow2 image")
            version, backing_offset, backing_len, self.cluster_bits = struct.unpack(
                ">IQII", hdr[4:24])
            self.l1_size, self.l1_offset = struct.unpack(">IQ", hdr[36:48])
            nb_snaps, snaps_offset = struct.unpack(">IQ", hdr[60:72])
            incompat = struct.unpack(">Q", hdr[72:80])[0] if version >= 3 else 0
            if incompat & QCOW2_CORRUPT:
                raise ValueError("image is marked corrupt")
            if incompat & QCOW2_EXTERNAL_DATA:
                raise ValueError("external data files are not supported")
            self.extended = bool(incompat & QCOW2_EXTENDED_L2)
            self.csize = 1 << self.cluster_bits
            # extended L2: 32 subclusters per cluster, each entry 16 bytes
            self.unit = self.csize // 32 if self.extended else self.csize
            self.backing = None
            if backing_offset:
                self.backing = self.read(backing_offset, backing_len).decode(errors="replace")
            self.snapshots = []  # (name, epoch, l1 offset, l1 size)
            pos = snaps_offset
            for _ in range(nb_snaps):
                (l1_offset, l1_size, id_len, name_len, date_sec, _nsec, _clock,
                 _vmstate, extra_len) = struct.unpack(">QIHHIIQII", self.read(pos, 40))
                pos += 40 + extra_len + id_len
                name = self.read(pos, name_len).decode(errors="replace")
                pos += name_len
                pos += -(pos - snaps_offset) % 8  # entries are padded to 8 bytes
                self.snapshots.append((name, date_sec, l1_offset, l1_size))
        except BaseException:
            self.close()
            raise

    def read(self, offset: int, length: int) -> bytes:
        self.read_ranges.append((offset, length))
        return os.pread(self.fd, length, offset)

    def close(self) -> None:
        """Drop the pages this view read from the page cache, then close. Only
        those pages: a guest with cache=writeback keeps the rest of its cache."""
        page = os.sysconf("SC_PAGE_SIZE")
        try:
            for offset, length in self.read_ranges:
                # whole pages only, or the kernel keeps a partly covered one
                start = offset - offset % page
                end = offset + length + -(offset + length) % page
                os.posix_fadvise(self.fd, start, end - start, os.POSIX_FADV_DONTNEED)
        finally:
            os.close(self.fd)

    def stored(self, offset: int, length: int) -> int:
        """Bytes of [offset, offset + length) that hold data in the file."""
        starts, ends = self._starts, self._ends
        total = 0
        i = max(bisect.bisect_right(starts, offset) - 1, 0)
        while i < len(starts) and starts[i] < offset + length:
            total += max(0, min(ends[i], offset + length) - max(starts[i], offset))
            i += 1
        return total

    def read_l1(self, offset: int, size: int) -> list[int]:
        return [e & QCOW2_OFFSET_MASK
                for e in struct.unpack(f">{size}Q", self.read(offset, 8 * size))]

    def entries(self, l2_offset: int) -> list[tuple[int, int, int, int]]:
        """Per guest cluster of one L2 table: (index, host offset, bitmask of
        units holding data, bitmask of units that hide the backing file).
        A unit is the cluster, or with extended L2 one of its 32 subclusters."""
        table = self.read(l2_offset, self.csize)
        # An extended table whose bitmaps are all zero holds nothing: no
        # subcluster is allocated or reads as zeros. Overlays of a volume
        # chain are mostly such tables, and testing the table as a whole
        # instead of entry by entry is some 20 times faster. A compressed
        # cluster has a zero bitmap too, so its flag byte (every 16th byte)
        # is looked for first. Neither test depends on the byte order.
        if self.extended and not table[0::16].translate(None, QCOW2_NOT_COMPRESSED) \
                and not any(array.array("Q", table)[1::2]):
            return []
        raw = struct.unpack(f">{self.csize // 8}Q", table)
        words = list(zip(raw[0::2], raw[1::2])) if self.extended else [(e, 0) for e in raw]
        full = (1 << 32) - 1 if self.extended else 1
        out = []
        for index, (e, bitmap) in enumerate(words):
            if e & QCOW2_COMPRESSED:  # compressed: whole cluster, size in 512-byte sectors
                cbits = 62 - (self.cluster_bits - 8)
                host = e & ((1 << cbits) - 1)
                sectors = ((e >> cbits) & ((1 << (self.cluster_bits - 8)) - 1)) + 1
                data = full if self.stored(host, sectors * 512) else 0
                out.append((index, host, data, full))
                continue
            host = e & QCOW2_OFFSET_MASK
            if self.extended:
                alloc, zero = bitmap & full, bitmap >> 32
            else:
                alloc, zero = (1 if host else 0), e & 1
            data = 0
            if host and alloc & ~zero:
                stored = self.stored(host, self.csize)
                if stored == self.csize:  # the common cases first: fully stored
                    data = alloc & ~zero & full
                elif stored:  # partly stored: look at each unit
                    for k in range(32 if self.extended else 1):
                        if alloc >> k & 1 and not zero >> k & 1 and \
                                self.stored(host + k * self.unit, self.unit):
                            data |= 1 << k
            if data or alloc or zero:
                out.append((index, host, data, alloc | zero))
        return out

    def clusters(self, l2_offset: int) -> set[tuple[int, int]]:
        """Clusters of one L2 table that hold data, as (host offset, bytes).

        A preallocated table points to clusters that mostly lie all in a hole
        or all in data, so the table's host span is checked first and each
        cluster only where the span is mixed: on the lab cluster about 8 s per
        TiB of virtual size instead of the 33 s entries() takes."""
        if self.extended:
            return self._clusters_slow(l2_offset)
        raw = struct.unpack(f">{self.csize // 8}Q", self.read(l2_offset, self.csize))
        if any(e & QCOW2_COMPRESSED for e in raw):
            return self._clusters_slow(l2_offset)
        # allocated and not reading as zeros (bit 0)
        hosts = [h for h in (e & QCOW2_OFFSET_MASK for e in raw if not e & 1) if h]
        if not hosts:
            return set()
        csize = self.csize
        lo, hi = min(hosts), max(hosts) + csize
        stored = self.stored(lo, hi - lo)
        if not stored:
            return set()
        if stored == hi - lo:
            return {(h, csize) for h in hosts}
        # A cluster counts whole if any of it holds data, as in entries()
        starts, ends = self._starts, self._ends
        out = set()
        for h in hosts:
            i = bisect.bisect_right(starts, h) - 1
            if (i >= 0 and ends[i] > h) or (i + 1 < len(starts) and starts[i + 1] < h + csize):
                out.add((h, csize))
        return out

    def _clusters_slow(self, l2_offset: int) -> set[tuple[int, int]]:
        return {(host, bin(data).count("1") * self.unit)
                for _, host, data, _ in self.entries(l2_offset) if data}

    def ranges(self) -> tuple[Ranges, Ranges]:
        """Guest byte ranges of the current image: (holding data, hiding the backing file)."""
        data: Ranges = []
        cover: Ranges = []
        per_l2 = self.csize // (16 if self.extended else 8)
        for i, l2_offset in enumerate(self.read_l1(self.l1_offset, self.l1_size)):
            if not l2_offset:
                continue
            full = (1 << 32) - 1 if self.extended else 1
            for index, _, data_mask, cover_mask in self.entries(l2_offset):
                base = (i * per_l2 + index) * self.csize
                for ranges, mask in ((data, data_mask), (cover, cover_mask)):
                    if mask == full:
                        add_range(ranges, base, base + self.csize)
                        continue
                    for k in range(32 if self.extended else 1):
                        if mask >> k & 1:
                            add_range(ranges, base + k * self.unit,
                                      base + (k + 1) * self.unit)
        return data, cover


def qcow2_internal_usage(path: str) -> tuple[int, int, list[tuple[str, int, int]], bool]:
    """Internal snapshots of one image: (current, held by snapshots, [(snapshot,
    epoch, bytes only it holds)], whether holes went unreported). Data only,
    without qcow2 metadata."""
    img = Qcow2(path)
    try:
        l1s = [img.read_l1(img.l1_offset, img.l1_size)]
        l1s += [img.read_l1(o, n) for _, _, o, n in img.snapshots]
        # A data cluster always stays at the same guest offset, so the images
        # are compared L1 entry by L1 entry; a shared L2 table holds nothing
        # of its own.
        current = held = 0
        exclusive = [0] * len(img.snapshots)
        for i in range(max(len(l1) for l1 in l1s)):
            offsets = [l1[i] if i < len(l1) else 0 for l1 in l1s]
            tables = {o: img.clusters(o) for o in set(offsets) if o}
            active = tables.get(offsets[0], set())
            current += sum(size for _, size in active)
            owners: dict[tuple[int, int], list[int]] = defaultdict(list)
            for k, o in enumerate(offsets[1:]):
                if o and o != offsets[0]:
                    for c in tables[o] - active:
                        owners[c].append(k)
            for (_, size), who in owners.items():
                held += size
                if len(who) == 1:
                    exclusive[who[0]] += size
    finally:
        img.close()
    return current, held, [(name, date, exclusive[k])
                           for k, (name, date, _, _) in enumerate(img.snapshots)], img.no_holes


def qcow2_chain_usage(layers: list[tuple[str | None, str]]) -> tuple[
        int, int, list[tuple[str, int]], bool]:
    """A volume chain, newest first as (snapshot name or None for the current
    volume, path): (current, held by snapshots, [(snapshot, bytes deleting
    it frees)], whether holes went unreported).

    Deleting a snapshot merges it with its child, the next newer volume, and
    removes one file; what it frees is its data that the child hides.
    """
    read = []
    no_holes = False
    for name, path in layers:
        img = Qcow2(path)
        try:
            read.append((name, *img.ranges()))
            no_holes = no_holes or img.no_holes
        finally:
            img.close()
    current = all_data = 0
    hidden: Ranges = []  # hidden by the newer volumes
    for _, data, cover in read:
        current += ranges_len(ranges_op(data, hidden, lambda a, b: a and not b))
        all_data += ranges_len(data)
        hidden = ranges_op(hidden, cover, lambda a, b: a or b)
    freed = [(name, ranges_len(ranges_op(data, read[k - 1][2], lambda a, b: a and b)))
             for k, (name, data, _) in enumerate(read) if k]
    return current, all_data - current, freed, no_holes  # type: ignore[return-value]


def read_volume_chains(sid: str, vmid: int, folder: str, names: list[str],
                       no_holes: list[str]) -> list[Record]:
    """One guest's volumes on a dir storage with snapshot-as-volume-chain.
    Volumes measured without hole reporting are added to no_holes."""
    recs: list[Record] = []
    snap_files = {n for n in names if n.startswith("snap-")}
    in_chain: set[str] = set()
    for name in names:
        if name in snap_files:
            continue
        path = os.path.join(folder, name)
        allocated = os.stat(path).st_blocks * 512
        if not name.endswith(".qcow2"):
            recs.append(disk_rec(vmid, allocated, 0))
            continue
        layers: list[tuple[str | None, str]] = [(None, path)]
        snap_re = re.compile(rf"^snap-(.+)-{re.escape(name)}$")
        backing = Qcow2(path)
        try:
            nxt = backing.backing
        finally:
            backing.close()
        while nxt and snap_re.match(os.path.basename(nxt)):
            file = os.path.basename(nxt)
            if file in in_chain or not os.path.isfile(os.path.join(folder, file)):
                raise ValueError(f"broken volume chain at {file}")
            in_chain.add(file)
            layers.append((snap_re.match(file).group(1),  # type: ignore[union-attr]
                           os.path.join(folder, file)))
            img = Qcow2(os.path.join(folder, file))
            try:
                nxt = img.backing
            finally:
                img.close()
        current, held, freed, upper = qcow2_chain_usage(layers)
        alloc = {snap: os.stat(p).st_blocks * 512 for snap, p in layers}
        total = sum(alloc.values())
        basis = UPPER if upper else EXACT
        if upper:  # no figure can be more than the files hold
            no_holes.append(path)
            current, held = min(current, total), min(held, total)
            freed = [(snap, min(size, alloc[snap])) for snap, size in freed]
        # No date: a snapshot file keeps the mtime of the last write before
        # the snapshot. Snapshots in the guest config are dated from there.
        recs += [snap_rec(vmid, snap, size, None, sid, basis) for snap, size in freed]
        recs.append(disk_rec(vmid, current, held, total=total, basis=basis))
    for file in sorted(snap_files - in_chain):  # left over, not part of any chain
        path = os.path.join(folder, file)
        m = CHAIN_FILE_RE.match(file)
        size = os.stat(path).st_blocks * 512
        recs.append(snap_rec(vmid, f"{m.group(1) if m else file} (unchained file)",
                             size, None, sid))
        recs.append(disk_rec(vmid, 0, size))
    return recs


def read_dir_volume(sid: str, vmid: int, path: str) -> Record:
    """A container's rootfs as a plain directory (subvol-<id>-disk-N), which
    has no snapshots. du walks every file, which takes a while."""
    try:
        size = int(run(["du", "-s", "-B1", path]).split()[0])
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError) as e:
        warn(f"storage {sid}: {path} not measured: {describe(e)}")
        UNREAD.append(path)
        return disk_rec(vmid, None, 0)
    return disk_rec(vmid, size, 0)


def read_files(sid: str, cfg: dict[str, Any], _need_current: bool) -> list[Record]:
    if cfg["type"] in ("nfs", "cifs") and not os.path.ismount(cfg["path"]):
        raise ReportError(f"{cfg['path']} is not mounted")
    base = os.path.join(cfg["path"], "images")
    if not os.path.isdir(base):
        return []
    recs: list[Record] = []
    no_holes: list[str] = []
    for vmid_dir in sorted(os.listdir(base)):
        folder = os.path.join(base, vmid_dir)
        if not os.path.isdir(folder):
            continue  # not a guest's folder; Proxmox VE ignores it too
        for name in sorted(os.listdir(folder)):
            ident = vol_id(name)
            path = os.path.join(folder, name)
            if ident and os.path.isdir(path):  # container rootfs as a directory
                recs.append(read_dir_volume(sid, ident[0], path))
        names = sorted(n for n in os.listdir(folder)
                       if os.path.isfile(os.path.join(folder, n))
                       and (vol_id(n) or CHAIN_FILE_RE.match(n)))
        states = [n for n in names if vol_id(n) and vol_id(n)[1] == "state"]  # type: ignore[index]
        for name in states:
            vmid = vol_id(name)[0]  # type: ignore[index]
            alloc = os.stat(os.path.join(folder, name)).st_blocks * 512
            recs.append(state_rec(vmid, state_suffix(name), alloc))
        names = [n for n in names if n not in states]
        if not names or not vmid_dir.isdigit():
            continue
        vmid = int(vmid_dir)
        if cfg.get("snapshot-as-volume-chain"):
            try:
                recs += read_volume_chains(sid, vmid, folder, names, no_holes)
            except (OSError, ValueError, struct.error) as e:
                warn(f"storage {sid}: volumes of {vmid} not measured: {e}")
                UNREAD.append(folder)
            continue
        for name in names:
            path = os.path.join(folder, name)
            allocated = os.stat(path).st_blocks * 512
            if not name.endswith(".qcow2"):
                recs.append(disk_rec(vmid, allocated, 0))
                continue
            try:
                current, held, snaps, upper = qcow2_internal_usage(path)
            except (OSError, ValueError, struct.error) as e:
                warn(f"storage {sid}: {path} not measured: {e}")
                UNREAD.append(path)
                recs.append(disk_rec(vmid, None, None, total=allocated, basis=LOWER))
                continue
            basis = UPPER if upper else EXACT
            if upper:  # no figure can be more than the file holds
                no_holes.append(path)
                current, held = min(current, allocated), min(held, allocated)
                snaps = [(s, epoch, min(size, allocated)) for s, epoch, size in snaps]
            recs += [snap_rec(vmid, s, size, epoch, sid, basis) for s, epoch, size in snaps]
            # total is the file's allocation, which includes qcow2 metadata
            total = allocated if upper else max(allocated, current + held)
            recs.append(disk_rec(vmid, current, held, total=total, basis=basis))
    if no_holes:
        hint = ", mount with vers=4.2" if cfg["type"] == "nfs" else ""
        warn(f"{sid}: no hole reporting, qcow2 sizes are upper bounds{hint}")
    return recs


# --- lvm ---------------------------------------------------------------------

def read_lvm(sid: str, cfg: dict[str, Any], _need_current: bool) -> list[Record]:
    """Thick LVM. With snapshot-as-volume-chain every snapshot is an LV of its
    own. LVs are fully allocated and all LVs of a disk are sized for the whole
    disk, so deleting a snapshot frees one LV of that size: its own, or for
    the oldest snapshot its child's, which is the same size. The chain order
    itself cannot be read without activating the LVs, and activation is a
    change: the LV may be active on another node. lvs reports LV sizes
    without activating anything. Thin pools and thin volumes in the same VG
    belong to an lvmthin storage and are skipped."""
    out = run(["lvs", "--noheadings", "--nosuffix", "--units", "b", "--separator", "|",
               "-o", "lv_name,lv_size,lv_attr,pool_lv", cfg["vgname"]])
    snap_re = re.compile(r"^snap_((?:vm|base)-(\d+)-disk-\d+)_(.+)\.qcow2$")
    recs: list[Record] = []
    held: dict[str, int] = defaultdict(int)
    current: dict[str, int] = {}
    for line in out.splitlines():
        if not line.strip():
            continue
        name, size, attr, pool_lv = line.strip().split("|")
        if pool_lv or attr[:1] in ("t", "V"):  # thin pool or thin volume
            continue
        m = snap_re.match(name)
        if m:
            # No date: lv_time is when the LV was created, which is when the
            # snapshot before it was taken
            recs.append(snap_rec(int(m.group(2)), m.group(3), int(size), None, sid))
            held[m.group(1)] += int(size)
            continue
        ident = vol_id(name)
        if not ident:
            continue
        vmid, kind = ident
        if kind == "state":
            recs.append(state_rec(vmid, state_suffix(name), int(size)))
        else:
            current[name.split(".")[0]] = int(size)
    for vol in sorted(set(current) | set(held)):
        recs.append(disk_rec(int(vol.split("-")[1]), current.get(vol, 0), held[vol]))
    return recs


READERS: dict[str, Callable[[str, dict[str, Any], bool], list[Record]]] = {
    "zfspool": read_zfs, "lvmthin": read_lvmthin, "btrfs": read_btrfs,
    "dir": read_files, "nfs": read_files, "cifs": read_files, "lvm": read_lvm,
}
SUPPORTED = {"rbd", *READERS}


def collect(jobs: list[dict[str, Any]]) -> tuple[list[Record], bool]:
    """Read the given storages on this node. Returns (records, all succeeded)."""
    recs: list[Record] = []
    ok = True
    rbd_reader = None
    for job in jobs:
        sid, cfg = job["id"], job["cfg"]
        # a local storage's warnings name the node; a shared one is the same everywhere
        WARN_CTX.node = None if job.get("vmids") is None else socket.gethostname()
        try:
            if cfg["type"] == "rbd":
                rbd_reader = rbd_reader or RbdReader()
                found = rbd_reader.read(sid, cfg, job["need_current"])
            else:
                found = READERS[cfg["type"]](sid, cfg, job["need_current"])
            found = located_here(found, job.get("vmids"))
        except (ReportError, OSError, ValueError, KeyError,
                subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
            warn(f"{sid} not read: {describe(e)}")
            ok = False
            continue
        recs += found
        # only about guests located here: a volume of another node's guest is
        # inactive here as a matter of course
        unmeasured = sorted({r["vmid"] for r in found if r["t"] == "disk" and r.get("inactive")})
        if unmeasured and job["need_current"]:
            warn(f"{sid}: no usage for guests {', '.join(map(str, unmeasured))}, "
                 "volumes inactive")
        if any(r["t"] == "pool" and r["inactive"] for r in found):
            warn(f"{sid}: no snapshot space estimate, volumes in the pool inactive")
    WARN_CTX.node = None
    return recs, ok and not UNREAD


def located_here(recs: list[Record], vmids: list[int] | None) -> list[Record]:
    """Only the records of guests located on this node: a local storage can also
    hold replicas (ZFS storage replication) or leftovers of a migration."""
    if vmids is None:  # a shared storage, read once for all guests
        return recs
    here = set(vmids)
    kept = []
    for r in recs:
        if r["t"] != "pool":
            if r["vmid"] in here:
                kept.append(r)
        elif set(r["vmids"]) & here:
            # The estimate covers the whole pool; credit it to no single guest
            # when guests of other nodes hold snapshots there too
            kept.append({**r, "foreign": not set(r["vmids"]) <= here})
    return kept


def collect_remote(node: str, ip: str, jobs: list[dict[str, Any]]) -> tuple[list[Record], bool]:
    """Run the collection step of this script on another node over the cluster's SSH."""
    source = os.path.abspath(sys.argv[0])
    if not os.path.isfile(source):
        warn(f"node {node} not read: run the script from a file to read other nodes")
        return [], False
    cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
           "-o", f"HostKeyAlias={node}"]
    known_hosts = f"/etc/pve/nodes/{node}/ssh_known_hosts"
    if os.path.exists(known_hosts):  # where Proxmox VE keeps node keys since 8.x
        cmd += ["-o", f"UserKnownHostsFile={known_hosts}"]
    cmd += [f"root@{ip}", "python3 - --collect " + shlex.quote(json.dumps(jobs))]
    try:
        with open(source, "rb") as f:
            res = subprocess.run(cmd, stdin=f, capture_output=True, timeout=NODE_TIMEOUT)
    except subprocess.TimeoutExpired:
        warn(f"node {node} not read: no answer within {NODE_TIMEOUT}s")
        return [], False
    for line in res.stderr.decode(errors="replace").splitlines():
        line = CTRL_RE.sub("", line)
        # warnings of the collection step name their node; anything else does not
        print(line if line.startswith("Warning: ") else f"{node}: {line}", file=sys.stderr)
    if res.returncode not in (0, 1) or not res.stdout.strip():
        warn(f"node {node} not read: ssh or the collection step exited {res.returncode}")
        return [], False
    lines = res.stdout.decode(errors="replace").strip().splitlines()
    try:
        # The records are the last line: a login banner may come before them
        return json.loads(lines[-1])["records"], res.returncode == 0
    except (ValueError, KeyError, TypeError) as e:
        warn(f"node {node} not read: unexpected output of the collection step ({e})")
        return [], False


# --- the report --------------------------------------------------------------

def worst(*bases: str | None) -> str | None:
    order = [EXACT, LOWER, UPPER, ESTIMATE]
    known = {b for b in bases if b}
    if {LOWER, UPPER} <= known:  # parts too low and parts too high
        return ESTIMATE
    return max(known, key=order.index) if known else None


class Guest:
    """One guest's records, split by its Proxmox VE snapshots."""

    def __init__(self) -> None:
        self.recs: list[Record] = []
        self.estimates: dict[str, int] = {}  # LVM-thin pool label -> bytes credited

    def split(self, pve_snaps: set[str]) -> tuple[
            dict[str, tuple[int | None, str | None]],
            list[tuple[str, int | None, int | None, str, str | None]],
            dict[str, int | None], str | None]:
        """Returns (size and basis per PVE snapshot, other snapshots as (name,
        bytes, epoch, note, basis), current/snapshots_size/total, basis)."""
        per: dict[str, dict[str, Any]] = {}
        sums = {"current": 0, "snapshots_size": 0, "total": 0}
        measured: set[str] = set()  # figures with at least one measured part
        unmeasured: set[str] = set()  # figures with at least one part not measured
        flags: set[str] = set()

        def add_snap(name: str, size: int | None, epoch: int | None = None,
                     storage: str | None = None, basis: str = EXACT) -> None:
            e = per.setdefault(name, {"bytes": 0, "known": False, "unknown": False,
                                      "epoch": None, "storage": None, "basis": set()})
            if size is None:
                e["unknown"] = True
            else:
                e["bytes"] += size
                e["known"] = True
                e["basis"].add(basis)
            if epoch:
                e["epoch"] = epoch if e["epoch"] is None else min(e["epoch"], epoch)
            e["storage"] = e["storage"] or storage  # None: only a RAM state volume

        def count(key: str, size: int | None) -> None:
            if size is None:
                flags.add(LOWER)
                unmeasured.add(key)
            else:
                sums[key] += size
                measured.add(key)

        for r in self.recs:
            if r["t"] == "snap":
                add_snap(r["name"], r["bytes"], r["epoch"], r["storage"],
                         r.get("basis", EXACT))
            elif r["t"] == "disk":
                cur, held, total = r["current"], r["held"], r["total"]
                flags.add(r["basis"])
                covered = held is None and r["pool"] in self.estimates
                count("current", cur)
                if not covered:
                    count("snapshots_size", held)
                if total is None and cur is not None:
                    # held unknown: a lower bound, flagged above; covered by a
                    # pool estimate: the estimate is added below
                    total = cur + (held or 0)
                count("total", total)
            else:  # RAM state volume
                size, suffix = r["bytes"], r["suffix"]
                if suffix.startswith(HIBERNATE_PREFIX) and suffix not in pve_snaps:
                    count("current", size)  # freed by resuming the VM
                else:
                    add_snap(suffix, size)
                    count("snapshots_size", size)
                count("total", size)
        for est in self.estimates.values():
            count("snapshots_size", est)
            count("total", est)
            flags.add(ESTIMATE)

        sizes: dict[str, tuple[int | None, str | None]] = {}
        others = []
        for name, e in per.items():
            size = e["bytes"] if e["known"] else None
            sbasis = None if size is None else (
                worst(*e["basis"], LOWER if e["unknown"] else None) or EXACT)
            if name in pve_snaps:
                sizes[name] = (size, sbasis)
            elif name == TEMPLATE_SNAP:
                continue
            elif name.startswith(REPLICATION_PREFIX):
                others.append((name, size, e["epoch"], REPLICATION_NOTE, sbasis))
            elif e["storage"] is None:
                others.append((name, size, e["epoch"], ORPHAN_STATE, sbasis))
            else:
                others.append((name, size, e["epoch"],
                               ORPHAN_SNAP.format(storage=e["storage"]), sbasis))
        # A figure is unknown only when none of its parts could be measured
        figures: dict[str, int | None] = {
            k: None if k in unmeasured and k not in measured else v
            for k, v in sums.items()}
        basis = (worst(*flags) or EXACT) if any(v is not None for v in figures.values()) else None
        return sizes, others, figures, basis


def human(n: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(n) < 1024:
            return f"{n} B" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} PiB"


def cell(value: Any, col: str, for_csv: bool) -> Any:
    if value is None:
        return "" if for_csv else "-"
    if col in SIZE_COLS and not for_csv:
        return human(value)
    if not isinstance(value, str):
        return value if for_csv else str(value)
    value = clean(value)
    if for_csv and value.startswith(CSV_FORMULA_START):
        value = "'" + value  # keep spreadsheets from running it as a formula
    return value


def output(rows: list[dict[str, Any]], cols: list[str], a: argparse.Namespace) -> None:
    """Print the rows, sorted by --sort if given: numbers largest first, as the
    point is to see what uses the most, and text from A to Z; --reverse turns
    that round. Empty cells come last either way."""
    if a.sort:
        def key(r: dict[str, Any]) -> Any:
            v = r[a.sort]
            return v.lower() if isinstance(v, str) else v
        filled = [r for r in rows if r[a.sort] not in (None, "")]
        empty = [r for r in rows if r[a.sort] in (None, "")]
        numeric = bool(filled) and not isinstance(filled[0][a.sort], str)
        rows = sorted(filled, key=key, reverse=numeric != a.reverse) + empty
    elif a.reverse:
        rows = rows[::-1]
    (print_csv if a.csv else print_table)(rows, cols)


def print_table(rows: list[dict[str, Any]], cols: list[str]) -> None:
    table = [[c.upper() for c in cols]]
    table += [[cell(r[c], c, False) for c in cols] for r in rows]
    widths = [max(len(row[i]) for row in table) for i in range(len(cols) - 1)]
    for row in table:
        print("  ".join(v.ljust(w) for v, w in zip(row, widths)) + "  " + row[-1])


def print_csv(rows: list[dict[str, Any]], cols: list[str]) -> None:
    w = csv.DictWriter(sys.stdout, fieldnames=cols)
    w.writeheader()
    for r in rows:
        w.writerow({c: cell(r[c], c, True) for c in cols})


def age_days(now: float, epoch: int | None) -> int | None:
    return int((now - epoch) // 86400) if epoch else None


def fmt_date(epoch: int | None) -> str | None:
    return datetime.fromtimestamp(epoch).strftime("%Y-%m-%d %H:%M") if epoch else None


def in_age_range(age: int | None, min_age: int, max_age: int | None) -> bool:
    """An undated snapshot passes --min-age, as hiding what cannot be dated hides
    leaks, but not --max-age, which asks for recent ones."""
    if age is None:
        return max_age is None
    return age >= min_age and (max_age is None or age <= max_age)


DISK_KEY_RE = re.compile(r"(?:scsi|sata|ide|virtio|mp)\d+|efidisk0|tpmstate0|rootfs")
SIZE_RE = re.compile(r"(?:^|,)size=(\d+(?:\.\d+)?)([KMGT]?)(?:,|$)")


def provisioned(guest: dict[str, Any]) -> tuple[int, int] | None:
    """The volumes in the guest's current config and the sum of their configured
    sizes. Left out, as they are not on a guest's storage: passed-through devices,
    and CD-ROMs other than cloud-init. None when the config cannot be read."""
    kind = "qemu-server" if guest["type"] == "qemu" else "lxc"
    path = os.path.join(PVE_NODES, guest["node"], kind, f"{guest['vmid']}.conf")
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except OSError as e:
        warn(f"{guest['type']} {guest['vmid']}: config not read, no provisioned size: {e}")
        return None
    disks = total = 0
    for line in lines:
        if line.startswith("["):
            break  # snapshot and pending sections follow the current config
        key, sep, value = line.partition(":")
        if not sep or not DISK_KEY_RE.fullmatch(key):
            continue
        volume = value.strip().split(",")[0]
        if volume.startswith("/") or ":" not in volume:
            continue
        if "media=cdrom" in value and "cloudinit" not in value:
            continue
        m = SIZE_RE.search(value.strip())
        if m:
            disks += 1
            total += int(float(m.group(1)) * 1024 ** " KMGT".index(m.group(2) or " "))
    return disks, total


def fetch_snapshots(guest: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]] | None]:
    path = f"/nodes/{guest['node']}/{guest['type']}/{guest['vmid']}/snapshot"
    try:
        snaps = pvesh(path) or []
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
        warn(f"{guest['type']} {guest['vmid']} on {guest['node']}, skipped: {describe(e)}")
        return guest, None
    return guest, [s for s in snaps if s["name"] != "current"]


def plan_storages(wanted: list[str], nodes: dict[str, dict[str, Any]],
                  need_current: bool, located: dict[str, list[int]]
                  ) -> tuple[dict[str, list[dict[str, Any]]], bool]:
    """Which node reads which storage: a shared one once, on this node if it has
    the storage; a local one on each node that has guests, for those guests
    only. Returns (plan, whether every storage will be read)."""
    cfgs = {s["storage"]: s for s in pvesh("/storage") or []}
    local = next((n for n, v in nodes.items() if v.get("local")), socket.gethostname())

    if wanted == ["all"]:
        ids = [sid for sid, c in sorted(cfgs.items())
               if c["type"] in SUPPORTED and not c.get("disable")
               and {"images", "rootdir"} & set(c.get("content", "").split(","))]
    else:
        ids = wanted
        for sid in ids:
            if sid not in cfgs:
                raise ReportError(f"no storage {sid!r} in the cluster")
            if cfgs[sid]["type"] not in SUPPORTED:
                raise ReportError(f"storage {sid!r} is of type {cfgs[sid]['type']!r}; "
                                  f"supported: {', '.join(sorted(SUPPORTED))}")

    plan: dict[str, list[dict[str, Any]]] = defaultdict(list)
    complete = True
    for sid in ids:
        cfg = cfgs[sid]
        job = {"id": sid, "cfg": cfg, "need_current": need_current}
        on = [n for n in (cfg["nodes"].split(",") if cfg.get("nodes") else sorted(nodes))
              if n in nodes]
        if cfg["type"] in SHARED_TYPES or cfg.get("shared"):
            online = [n for n in on if nodes[n].get("online")]
            if not online:
                warn(f"storage {sid} not read: no online node has it")
                complete = False
            else:
                plan[local if local in online else online[0]].append({**job, "vmids": None})
            continue
        for node in on:
            if not located.get(node):
                continue  # no guest lives there, so nothing on it is reported
            if not nodes[node].get("online"):
                warn(f"storage {sid} on {node} not read: node is offline")
                complete = False
            else:
                plan[node].append({**job, "vmids": located[node]})
    return plan, complete


def read_storages(plan: dict[str, list[dict[str, Any]]],
                  status: dict[str, dict[str, Any]]) -> tuple[list[Record], bool]:
    recs: list[Record] = []
    ok = True
    with ThreadPoolExecutor(max(len(plan), 1)) as pool:
        futures = []
        for node, jobs in plan.items():
            if status.get(node, {}).get("local") or node not in status:
                futures.append(pool.submit(collect, jobs))
            else:
                futures.append(pool.submit(collect_remote, node, status[node]["ip"], jobs))
        for node, f in zip(plan, futures):
            try:
                node_recs, node_ok = f.result()
            except Exception as e:  # noqa: BLE001 - one node must not end the report
                warn(f"node {node} not read: {type(e).__name__}: {e}")
                node_recs, node_ok = [], False
            recs += node_recs
            ok = ok and node_ok
    return recs, ok


def report(a: argparse.Namespace) -> bool:
    """Print the snapshots or the usage report. Returns False when a storage, node
    or guest could not be read."""
    ok = True
    usage = a.command == "usage"
    guests_recs: dict[int, Guest] = defaultdict(Guest)
    if not a.storage:
        a.storage = ["all"]
    if a.storage:
        if os.geteuid() != 0:
            raise ReportError("reading storages needs root: run it as root on a "
                              "Proxmox VE node")
    guests = [g for g in pvesh("/cluster/resources", "--type", "vm") or []
              if g.get("type") in ("qemu", "lxc")]
    if a.storage:
        nodes = {n["name"]: n for n in pvesh("/cluster/status") or []
                 if n.get("type") == "node"}
        located: dict[str, list[int]] = defaultdict(list)
        for g in guests:
            located[g["node"]].append(g["vmid"])
        plan, planned_all = plan_storages(a.storage, nodes, usage, located)
        recs, ok = read_storages(plan, nodes)
        ok = ok and planned_all
        for r in recs:
            if r["t"] == "pool":
                if r["held"] is not None and len(r["vmids"]) == 1 and not r.get("foreign"):
                    guests_recs[r["vmids"][0]].estimates[r["label"]] = r["held"]
                elif r["held"] is not None:
                    warn(f"{r['label']}: snapshots of guests "
                         f"{', '.join(map(str, r['vmids']))} hold about {human(r['held'])} "
                         "together, not split between them")
            else:
                guests_recs[r["vmid"]].recs.append(r)

    owners = {p["poolid"]: p.get("comment") for p in pvesh("/pools") or []}
    now = time.time()
    snap_rows: list[dict[str, Any]] = []
    vm_rows: list[dict[str, Any]] = []
    min_age, max_age = (0, None) if usage else (a.min_age, a.max_age)

    with ThreadPoolExecutor(PVESH_WORKERS) as pool:
        results = list(pool.map(fetch_snapshots, guests))

    for guest, snaps in results:
        if snaps is None:
            ok = False
            continue
        vmid = guest["vmid"]
        base = {"vmid": vmid, "type": guest["type"], "name": guest.get("name", ""),
                "node": guest["node"], "pool": guest.get("pool", ""),
                "owner": owners.get(guest.get("pool", ""), "")}
        sized = bool(a.storage) and vmid in guests_recs
        sizes, others, figures, basis = (guests_recs[vmid].split({s["name"] for s in snaps})
                                         if sized else ({}, [], {}, None))
        orphans = [o for o in others if o[3] != REPLICATION_NOTE]

        ages = []
        for s in snaps:
            age = age_days(now, s.get("snaptime"))
            ages.append(age)
            if in_age_range(age, min_age, max_age):
                size, sbasis = sizes.get(s["name"], (None, None))
                snap_rows.append({
                    **base, "age_days": age, "date": fmt_date(s.get("snaptime")),
                    "epoch": s.get("snaptime"),
                    "snapshot": s["name"], "size": size, "basis": sbasis,
                    "ram": "yes" if s.get("vmstate") else "no",
                    "description": s.get("description"),
                })
        for name, size, epoch, note, sbasis in others:
            age = age_days(now, epoch)
            ages.append(age)
            if in_age_range(age, min_age, max_age):
                snap_rows.append({
                    **base, "age_days": age, "date": fmt_date(epoch), "epoch": epoch,
                    "snapshot": name, "size": size, "basis": sbasis,
                    "ram": "yes" if note == ORPHAN_STATE else None,
                    "description": note,
                })

        if not usage:
            continue
        prov = provisioned(guest)
        if prov is None:
            ok = False
        dated = [x for x in ages if x is not None]
        vm_rows.append({
            **base, "disks": prov and prov[0], "provisioned": prov and prov[1],
            "snapshots": len(snaps), "orphans": len(orphans),
            "oldest_snapshot_days": max(dated) if dated else None,
            "current": figures.get("current"),
            "snapshots_size": figures.get("snapshots_size"),
            "total": figures.get("total"), "basis": basis,
        })

    if a.storage:
        strays = sorted(set(guests_recs) - {g["vmid"] for g in guests})
        if strays:
            warn(f"volumes for VMIDs not in this cluster, not reported: "
                 f"{', '.join(map(str, strays))}")

    if usage:
        vm_rows.sort(key=lambda r: (r["total"] or 0, r["provisioned"] or 0, -r["vmid"]),
                     reverse=True)
        rows, cols = vm_rows, USAGE_COLS
    else:
        # oldest first, undated last ("epoch" is not printed, only sorted by)
        snap_rows.sort(key=lambda r: (r["epoch"] is None, r["epoch"] or 0))
        rows, cols = snap_rows, SNAP_COLS
    output(rows, cols, a)
    return ok


# --- orphaned disks ----------------------------------------------------------

def alias_key(sid: str, cfg: dict[str, Any]) -> tuple[str, ...]:
    """What a storage points to: two storages with the same key show the same
    volumes, so a reference through either counts for both."""
    t = cfg["type"]
    if t == "rbd":
        mons = ",".join(sorted(re.split(r"[ ;,]+", cfg.get("monhost", "").strip())))
        return ("rbd", mons, cfg.get("pool", "rbd"), cfg.get("namespace", ""))
    if t in ("dir", "btrfs"):
        return ("path", os.path.normpath(cfg["path"]))
    if t == "nfs":
        return ("nfs", cfg.get("server", ""), cfg.get("export", ""))
    if t == "cifs":
        return ("cifs", cfg.get("server", ""), cfg.get("share", ""), cfg.get("subdir", ""))
    if t == "zfspool":
        return ("zfs", cfg["pool"])
    if t == "lvm":
        return ("lvm", cfg["vgname"])
    if t == "lvmthin":
        return ("lvmthin", cfg["vgname"], cfg["thinpool"])
    return ("storage", sid)


def is_shared(cfg: dict[str, Any]) -> bool:
    return cfg["type"] in SHARED_TYPES or bool(cfg.get("shared"))


def config_refs(cfgs: dict[str, dict[str, Any]]) -> tuple[
        set[tuple[str | None, tuple[str, ...], str]], set[tuple[str | None, str, str]],
        set[int], bool]:
    """Every volume any guest config references, in any section (current,
    snapshots, pending), as (node for a local storage or None, alias key,
    volume name), and as written, with the storage ID instead of the alias
    key. Also the VMIDs whose config could not be read."""
    refs: set[tuple[str | None, tuple[str, ...], str]] = set()
    literal: set[tuple[str | None, str, str]] = set()
    unreadable: set[int] = set()
    ok = True
    base = PVE_NODES
    if not os.path.isdir(base):
        raise ReportError(f"{base} not found: run it on a Proxmox VE node")
    for node in sorted(os.listdir(base)):
        for kind in ("qemu-server", "lxc"):
            folder = os.path.join(base, node, kind)
            if not os.path.isdir(folder):
                continue
            for conf in sorted(os.listdir(folder)):
                vmid = conf[:-5]
                if not (conf.endswith(".conf") and vmid.isdigit()):
                    continue
                try:
                    with open(os.path.join(folder, conf), encoding="utf-8",
                              errors="replace") as f:
                        lines = f.read().splitlines()
                except OSError as e:
                    warn(f"{kind} config {vmid} on {node} not read, its volumes are "
                         f"not reported: {e}")
                    unreadable.add(int(vmid))
                    ok = False
                    continue
                for line in lines:
                    if line.startswith(("#", "[")) or ":" not in line:
                        continue
                    value = line.partition(":")[2].strip().split(",")[0]
                    for prefix in ("file=", "volume="):
                        value = value[len(prefix):] if value.startswith(prefix) else value
                    sid, sep, volname = value.partition(":")
                    if sep and sid in cfgs:
                        cfg = cfgs[sid]
                        where = None if is_shared(cfg) else node
                        refs.add((where, alias_key(sid, cfg), volname))
                        literal.add((where, sid, volname))
    return refs, literal, unreadable, ok


def warn_aliases(cfgs: dict[str, dict[str, Any]]) -> set[str]:
    """Two storages on one pool or path are a misconfiguration: each shows the
    other's volumes, and rescan offers attached disks as unused ones. Returns
    the storages concerned."""
    groups: dict[tuple[str, ...], list[str]] = defaultdict(list)
    for sid, cfg in sorted(cfgs.items()):
        if not cfg.get("disable") and {"images", "rootdir"} & set(
                cfg.get("content", "").split(",")):
            groups[alias_key(sid, cfg)].append(sid)
    for key, sids in groups.items():
        if len(sids) > 1:
            warn(f"storage misconfiguration: {', '.join(sids)} point to the same "
                 f"{key[0]} storage ({', '.join(k for k in key[1:] if k)}). Each shows "
                 "the volumes of the other, and qm/pct rescan adds a disk attached "
                 "through one as an unused disk through the other; removing that "
                 "unused disk deletes the attached one. Keep one storage per pool.")
    return {sid for sids in groups.values() if len(sids) > 1 for sid in sids}


def list_content(node: str, sid: str) -> tuple[str, str, list[dict[str, Any]] | None]:
    try:
        items = pvesh(f"/nodes/{node}/storage/{sid}/content") or []
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError) as e:
        warn(f"storage {sid} on {node} not listed: {describe(e)}")
        return node, sid, None
    return node, sid, [i for i in items if i.get("content") in ("images", "rootdir")]


def orphaned_disks(a: argparse.Namespace) -> bool:
    """Print the volumes no guest config references. Returns False when a
    storage or config could not be read."""
    if os.geteuid() != 0:
        raise ReportError("orphaned-disks needs root: run it as root on a Proxmox VE node")
    ok = True
    cfgs = {c["storage"]: c for c in pvesh("/storage") or []}
    nodes = {n["name"]: n for n in pvesh("/cluster/status") or [] if n.get("type") == "node"}
    local = next((n for n, v in nodes.items() if v.get("local")), socket.gethostname())
    guests = {g["vmid"]: g for g in pvesh("/cluster/resources", "--type", "vm") or []
              if g.get("type") in ("qemu", "lxc")}
    replicas = {(j["target"], int(j["guest"])) for j in pvesh("/cluster/replication") or []
                if j.get("target") and j.get("guest")}
    refs, literal, unreadable, ok = config_refs(cfgs)
    aliased = warn_aliases(cfgs)
    phantoms: dict[int, list[str]] = defaultdict(list)  # attached, seen through an alias

    wanted = [] if a.storage in ([], ["all"]) else a.storage
    for sid in wanted:
        if sid not in cfgs:
            raise ReportError(f"no storage {sid!r} in the cluster")
    ids = wanted or [sid for sid, c in sorted(cfgs.items())
                     if not c.get("disable")
                     and {"images", "rootdir"} & set(c.get("content", "").split(","))]

    calls = []  # (node, sid)
    # Rescan reads every storage, so aliased ones are listed even when not
    # asked for, only to find the attached disks rescan would add
    for sid in ids + sorted(aliased - set(ids)):
        cfg = cfgs[sid]
        on = [n for n in (cfg["nodes"].split(",") if cfg.get("nodes") else sorted(nodes))
              if n in nodes]
        online = [n for n in on if nodes[n].get("online")]
        for n in sorted(set(on) - set(online)):
            if not is_shared(cfg):
                warn(f"storage {sid} on {n} not listed: node is offline")
                ok = False
        if is_shared(cfg):
            if online:
                calls.append((local if local in online else online[0], sid))
            else:
                warn(f"storage {sid} not listed: no online node has it")
                ok = False
        else:
            calls += [(n, sid) for n in online]

    with ThreadPoolExecutor(PVESH_WORKERS) as pool:
        listings = list(pool.map(lambda c: list_content(*c), calls))

    rows: list[dict[str, Any]] = []
    seen: set[tuple[str | None, tuple[str, ...], str]] = set()
    for node, sid, items in listings:
        if items is None:
            ok = False
            continue
        cfg = cfgs[sid]
        shared = is_shared(cfg)
        asked = sid in ids
        for item in items:
            vmid = item.get("vmid")
            volid = item.get("volid", "")
            volname = volid.partition(":")[2]
            vol = vol_id(os.path.basename(volname))
            if not vmid or (vol and vol[1] == "state"):
                continue  # not a guest's disk; RAM state is in the snapshot report
            key = (None if shared else node, alias_key(sid, cfg), volname)
            if key in refs and (key[0], sid, volname) not in literal:
                phantoms[int(vmid)].append(volid)  # rescan would add it as unused
            if key in refs or key in seen or not asked:
                continue
            seen.add(key)
            vmid = int(vmid)
            if vmid in unreadable or (not shared and (node, vmid) in replicas):
                continue
            size = item.get("size") or item.get("approximate-size")
            g = guests.get(vmid)
            if g is None:
                action = f"no guest {vmid} in the cluster: check it, then remove it by hand"
            elif not shared and g["node"] != node:
                action = (f"leftover: guest {vmid} lives on {g['node']}, rescan does not "
                          "see it: check it, then remove it by hand")
            else:
                tool = "qm disk rescan" if g["type"] == "qemu" else "pct rescan"
                action = f"on {g['node']}: {tool} --vmid {vmid} --dryrun 1, then without --dryrun"
                if not size:
                    action = f"size 0, which rescan skips: check it ({tool} --vmid {vmid})"
            rows.append({
                "node": "shared" if shared else node, "storage": sid, "volume": volid,
                "vmid": vmid, "guest": f"{g['type']} {g.get('name', '')}" if g else None,
                "guest_node": g["node"] if g else None, "size": size,
                "used": item.get("used"), "action": action,
            })
    for row in rows:
        if "rescan --vmid" in row["action"] and phantoms.get(row["vmid"]):
            row["action"] += (f"; careful: rescan also adds {', '.join(phantoms[row['vmid']])}, "
                              "an attached disk seen through a second storage on the "
                              "same pool; do not remove it")
    rows.sort(key=lambda r: (-(r["size"] or 0), r["volume"]))
    output(rows, ORPHAN_COLS, a)
    return ok


def add_sort(parser: argparse.ArgumentParser, cols: list[str]) -> None:
    parser.add_argument("--sort", type=str.lower, choices=cols, metavar="COLUMN",
                        help=f"sort by this column, numbers largest first, text A to Z: "
                             f"{', '.join(cols)}")
    parser.add_argument("--reverse", action="store_true",
                        help="reverse the order: smallest first with --sort")


def main() -> int:
    # -h shows the docstring up to the credits; the rest is in docs/pve_storage_report.md
    ap = argparse.ArgumentParser(usage="%(prog)s [-h] <command> [options]",
                                 description=__doc__.split("\nWritten by")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--collect", help=argparse.SUPPRESS)  # read step run on other nodes
    # the docstring lists the commands already
    sub = ap.add_subparsers(dest="command", metavar="<command>", help=argparse.SUPPRESS)

    # prog: without it a command's errors show the top-level usage line
    sp = sub.add_parser("snapshots", prog=f"{ap.prog} snapshots",
                        description="List every VM and container snapshot, oldest first, "
                                    "with its size. For the space per guest, see the "
                                    "usage command.")
    sp.add_argument("--storage", action="append", default=[],
                    help="storage ID to size snapshots on (repeatable); all storages "
                         "if omitted")
    sp.add_argument("--min-age", type=int, default=0, metavar="N",
                    help="only snapshots at least N days old, and undated ones")
    sp.add_argument("--max-age", type=int, metavar="N",
                    help="only snapshots at most N days old; leaves out undated ones")
    sp.add_argument("--csv", action="store_true", help="CSV output, sizes in bytes")
    add_sort(sp, SNAP_COLS)

    up = sub.add_parser("usage", prog=f"{ap.prog} usage",
                        description="One row per guest: its provisioned disk size, the "
                                    "space it uses without snapshots (current) and with "
                                    "them (total), largest first.")
    up.add_argument("--storage", action="append", default=[],
                    help="storage ID to read (repeatable); all storages if omitted")
    up.add_argument("--csv", action="store_true", help="CSV output, sizes in bytes")
    add_sort(up, USAGE_COLS)

    op = sub.add_parser("orphaned-disks", prog=f"{ap.prog} orphaned-disks",
                        description="List disk volumes that no guest config references, "
                                    "with the rescan call that adds them as unused disks.")
    op.add_argument("--storage", action="append", default=[],
                    help="storage ID to look on (repeatable); all storages if omitted")
    op.add_argument("--csv", action="store_true", help="CSV output, sizes in bytes")
    add_sort(op, ORPHAN_COLS)
    a = ap.parse_args()

    if a.collect:
        recs, ok = collect(json.loads(a.collect))
        print(json.dumps({"records": recs}))
        return 0 if ok else 1
    if not a.command:
        ap.print_help(sys.stderr)
        return 2
    cmd_parser = {"snapshots": sp, "usage": up, "orphaned-disks": op}[a.command]
    if a.command == "snapshots" and a.max_age is not None and a.max_age < a.min_age:
        sp.error("--max-age is lower than --min-age")
    if "all" in a.storage and len(a.storage) > 1:
        cmd_parser.error("--storage all cannot be combined with other storages")

    try:
        complete = orphaned_disks(a) if a.command == "orphaned-disks" else report(a)
    except ReportError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
        print(f"Error: {describe(e)}", file=sys.stderr)
        return 1
    if not complete:
        print("Error: the report is incomplete, see the warnings above", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
