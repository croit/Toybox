# `pve_storage_report.py`

Part of [Toybox](../README.md); its [requirements](../README.md#requirements),
[safety notes](../README.md#safety-notes) and [licence](../README.md#licence)
apply.

Reports on guest storage in the cluster, one command per report:

| Command | Report |
| --- | --- |
| `usage` | The space each guest uses, with and without its snapshots |
| `snapshots` | Every VM and container snapshot, its age, owner and the space it holds |
| `orphaned-disks` | Disk volumes that no guest config references, and what to do with each |

Without a command it prints a short help. `<command> -h` gives the options
of a command.

It only reads. Where a figure could only be had by changing something, such
as reserving a metadata snapshot of an LVM-thin pool, it is left out. Local
storages of other nodes are read over the cluster's own root SSH, by running
the script's read step there. A local storage counts only for the guests
located on that node, so replicas from ZFS storage replication and leftovers
of a migration are not counted twice. A shared storage is read once, on the
node the script runs on if it has the storage. LVs are never activated: an LV
may be active on another node.

Running guests are not disturbed. No disk is opened for writing or locked:
RBD images are opened read-only, which takes no exclusive lock, and qcow2
files are read without updating their access time, without readahead, and
their pages are dropped from the page cache again. What remains:

- `lvs` holds LVM's shared lock on a volume group for a moment, as Proxmox
  VE's status daemon does every 10 seconds; an `lvcreate` started in that
  moment waits for it.
- NFS and CIFS servers set access times themselves, and `du` and `btrfs
  filesystem du` update those of directories.
- For a guest with `cache=writeback`, dropping the pages read starts writing
  back the guest's changes to them early.
- `orphaned-disks` lists storages through Proxmox VE's content listing, as
  the web interface does. That runs `qemu-img info` on file images and
  prepares an enabled storage (activates an LVM-thin pool, imports a ZFS
  pool, mounts a share), as Proxmox VE's status daemon already does every
  10 seconds.

## `usage`

One row per guest, largest first:

| Column | Meaning |
| --- | --- |
| `DISKS`, `PROVISIONED` | The volumes in the guest's current config and the sum of their configured sizes. Passed-through devices and CD-ROMs other than cloud-init are left out, as is an unused disk, which has no size in the config |
| `CURRENT` | The space the guest uses without its snapshots, unused disks included |
| `SNAPSHOTS`, `ORPHANS`, `OLDEST_SNAPSHOT_DAYS` | How many snapshots it has, how many of them are orphaned, and the age of the oldest |
| `SNAPSHOTS_SIZE` | The space its snapshots hold, roughly what deleting all of them frees |
| `TOTAL` | The space it uses with its snapshots |

Thin provisioning
makes `CURRENT` lower than `PROVISIONED`; a linked clone counts only its own
data. On LVM-thin, the usage of an inactive volume cannot be read without
activating it, so it is left out and a warning names the guest. Volumes of
guests located on another node are left out without a warning. For each
snapshot on its own, use `snapshots`.

## `snapshots`

Lists the snapshots of every VM and container in the cluster, oldest first,
with its size and the resource pool and its comment as the owner. It also
lists what no Proxmox VE view shows:

- snapshots on a storage that are not in the guest config any more
  (`ORPHANED`), for example after a snapshot delete that failed half-way
- RAM state volumes without a snapshot

`--min-age` and `--max-age` narrow it to old or to recent snapshots. A
snapshot without a date counts as old: it passes `--min-age` but not
`--max-age`.

## `orphaned-disks`

Lists disk volumes that no guest config references, not in the current
config, a snapshot or a pending change. For each it says what to do:

| Case | Action shown |
| --- | --- |
| The guest exists, on the node that has the volume (or the storage is shared) | The `qm disk rescan` or `pct rescan` call, to run with `--dryrun 1` first on the guest's node. It adds the volume to the config as an unused disk, where you can attach or remove it |
| The guest lives on another node than the volume | A leftover, for example of a migration; rescan does not see it. Check it and remove it by hand |
| No guest has that VMID | Check it and remove it by hand, for example with `pvesm free` |

It improves on `qm disk rescan --dryrun 1` in three ways:

- One run covers the whole cluster, through the API, without SSH.
- It also finds volumes of VMIDs that no longer exist, and leftovers.
- Two storages on the same Ceph pool, path, VG or ZFS pool count as one. Rescan
  does not know this: with two storages on one pool, it offers a disk that is
  attached through one as an unused disk through the other, and removing that
  "unused" disk deletes the attached one. The report warns about such a
  storage misconfiguration, and where it names a rescan for a guest with such
  a disk, it names that disk as one rescan will add and that must not be
  removed. Keep one storage per pool.

Replicas of storage replication are skipped, and RAM state volumes are left
to `snapshots`. A volume that a running migration, clone or backup
is just creating can show up; run it again before acting.

## What the sizes mean

The `BASIS` column says how far a figure can be trusted: `exact`, `lower
bound` (part of it could not be measured), `upper bound` (the filesystem
reports no holes, see below) or `estimate`.

| Storage type | Size of one snapshot | Space held by a guest's snapshots |
| --- | --- | --- |
| `rbd` | What changed since the snapshot before it, as `rbd du` shows it; not what deleting it alone frees | Exact. Linked clones count only their own data |
| `zfspool` | What deleting it alone frees | Exact |
| `btrfs` | What deleting it alone frees | Lower bound: data shared only between snapshots is missed |
| `lvmthin` | Not available | Estimate: pool usage minus what the pool's active volumes map. Only when every other volume in the pool is active, and credited to a guest only when it is the only one with snapshots in the pool; otherwise a warning gives the pool figure |
| `dir`, `nfs`, `cifs` | What deleting it alone frees, read from the qcow2 image's cluster tables | Exact. The total is the file's allocation, qcow2 metadata included |
| `dir`, `nfs`, `cifs` with volume chain | Its data that the next newer volume hides, which deleting it merges away | Exact. Chain files that are not part of the chain are listed as orphaned |
| `lvm` with volume chain | The LV size: deleting a snapshot frees one LV | Exact |

Orphaned snapshots in a volume chain have no date: neither a file's mtime nor
an LV's creation time is when the snapshot was taken. A container rootfs kept
as a plain directory on a `dir`, `nfs` or `cifs` storage is measured with
`du`, which walks every file.

`nfs` and `cifs` storages are read like `dir`, with these differences:

- A share that is not mounted is reported as not read, and the exit status
  is 1; it is not taken for an empty storage.
- They are shared: read once, on the node the script runs on if it has the
  storage, otherwise on one that has it.
- Two storages count as one when server and export (`nfs`) or server, share
  and subdirectory (`cifs`) are the same, written the same way: a host name
  and its IP address count as two.
- The qcow2 figures need the share to report holes (`SEEK_DATA` and
  `SEEK_HOLE`), as Proxmox VE preallocates qcow2 metadata. NFS 4.2 does.
  NFS before 4.2 does not, and there the whole file counts as data:
  `CURRENT` and the snapshot sizes come out too high. The script notices a
  sparse file without holes and warns. It then marks the figures `upper
  bound` and caps them at what the files allocate; mount such storages with
  `vers=4.2`. Samba reports holes only for files with the sparse attribute:
  on a test share, the files Proxmox VE renames for a volume chain snapshot
  had lost it, so the snapshots of a volume chain on `cifs` showed as `upper
  bound`, while internal qcow2 snapshots were exact.

RAM state volumes are measured exactly on every type. `qemu-img` cannot give
qcow2 snapshot sizes (its `VM_SIZE` is RAM saved inside the image, which
Proxmox VE keeps in a separate volume), so the script reads the image's
metadata itself, without writing to it. For a running VM, QEMU may not have
written its latest metadata to the file yet.

## How long it takes

Measured on a lab cluster of three nested Proxmox VE 9.3 nodes (6 vCPUs
each on an AMD EPYC 7551P) with 11 guests. A run is mostly CPU time: cold
and warm page cache differed by 2 seconds at most.

| Part | On the lab | Grows with |
| --- | --- | --- |
| Cluster, guest and storage lists through `pvesh` | About 16 s for `usage` or `snapshots` on one storage, 18 s for `orphaned-disks`. One `pvesh` call takes about 2.6 s; eight run at a time | Guests: one call each for `usage` and `snapshots`. Storages times nodes for `orphaned-disks` |
| qcow2 with internal snapshots (`dir`, `nfs`, `cifs`) | About 8 s per TiB | The disk's virtual size, not the data in it, as Proxmox VE preallocates the metadata |
| qcow2 volume chain | About 0.3 s per TiB and file, plus 6 ms for each GiB of the disk the file has data in | Virtual size times the files in the chain; a snapshot file holds only what was written while it was current |
| RBD with `fast-diff` | Under 1 s for a 1 TiB image holding 1 GiB | The objects that hold data |
| ZFS, LVM-thin, LVM, Btrfs | Within the `pvesh` time at the lab's size | Not measured at scale; Btrfs walks the extents of every subvolume |

The shares were mounted over loopback, so network latency is not in these
figures. RBD images without `fast-diff` were not timed; they are read object
by object. As an example, 200 guests with 20 TiB of qcow2 disks would take
about 200 / 8 × 2.6 s ≈ 1 minute for the lists and 20 × 8 s ≈ 3 minutes
for the disks. Name the storages with `--storage` to read only those.

## Usage

```bash
python3 pve_storage_report.py usage                              # on every storage
python3 pve_storage_report.py usage --storage ceph-vm --storage local-zfs
python3 pve_storage_report.py usage --sort snapshots_size            # most snapshot space first
python3 pve_storage_report.py snapshots                          # on every storage
python3 pve_storage_report.py snapshots --storage local-zfs
python3 pve_storage_report.py snapshots --min-age 30 --csv > old-snapshots.csv
python3 pve_storage_report.py snapshots --max-age 7              # taken in the last week
python3 pve_storage_report.py orphaned-disks                     # on every storage
python3 pve_storage_report.py orphaned-disks --storage local-zfs --csv
```

| Command | Option | Default | Meaning |
| --- | --- | --- | --- |
| all | `--storage` | — | Storage to read; repeatable. Without it, or with `all`, every enabled storage that holds guest volumes |
| all | `--csv` | off | CSV output with sizes in bytes. Cells that a spreadsheet would run as a formula are prefixed with `'` |
| all | `--sort` | — | Sort by this column, named as in the header (`total`, `age_days`, `size` ...): numbers largest first, text from A to Z. Empty cells come last. Without it, each report keeps its own order |
| all | `--reverse` | off | Reverse the order: smallest first with `--sort` |
| `snapshots` | `--min-age` | `0` | Only snapshots at least this many days old, and undated ones |
| `snapshots` | `--max-age` | — | Only snapshots at most this many days old; undated ones are left out |

With `--storage`, only the storages named are read, so a guest with volumes elsewhere
shows less than it uses. A storage or node that cannot be read is named in a
warning, and the script exits with 1. It exits with 0 on success and with 2
on invalid arguments or without a command. `-h` gives a short help; this
page is the full documentation.
