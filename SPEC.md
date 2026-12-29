# qcow2-csi: clean-room specification

This document is the only input for implementing qcow2-csi. It says what the driver does and how it behaves from
the outside. Every design and implementation choice belongs to the implementer.

## Purpose

A Kubernetes cluster on one Talos Linux host with one disk needs volume snapshots, so a backup tool (such as Velero)
can back up running apps. Snapshot-capable drivers usually need a dedicated disk or partition (LVM, ZFS, Ceph) or a
heavy storage system. qcow2-csi is a standard CSI driver that stores each volume as a qcow2 image file in a folder on
Talos's default EPHEMERAL partition. It needs no extra disk or partition.

## Principles

- Data correctness comes before features and speed.
- Nothing destroys a volume or snapshot that is in use or is the only copy of its data.
- No telemetry and no outside network calls.
- Small enough for one person to understand and maintain.

## Minimalism

Minimalism is a requirement, not a preference. Each part is the smallest that meets this spec. Anything not needed
by a requirement here is left out: no "might be useful" features, options, layers or files. The gate checks every
budget below except the runtime and acceptance ones, which the acceptance gate checks; going over a budget fails it.

Each limit of lines, MiB, seconds or minutes below is the largest value measured on the release tree, on the target
environment and on the machine its check runs on (the CI runner for the gate), plus 25%, rounded up to two
significant figures. The Basis column gives the measurement, made on 0.2.1 with Talos v1.14.9 and Kubernetes
v1.37.4: four acceptance runs, two CI runs. A budget changes only with a new measurement, set the same way.

| Area | Budget | Basis |
| --- | --- | --- |
| Driver code | ≤ 2,000 lines, excluding tests and generated code; one person reads it in a day | 1,593 lines |
| Dependencies | Each direct dependency is named in the README with the reason it is needed | |
| Driver image | One image, ≤ 45 MiB compressed; no shell, package manager or build tools in it | 35.9 MiB |
| Other images | Only the standard Kubernetes CSI sidecars the capabilities above need | |
| Cluster objects | One DaemonSet, no Deployment, no own CRDs, webhooks or operators; one driver bundle, plus the optional snapshot bundle | |
| Settings | The trim interval only; every other behaviour is fixed, and defaults need no change | |
| Runtime cost | Driver pod anonymous memory (rss of all its containers) ≤ 82 MiB idle and ≤ 130 MiB at peak during the acceptance run; near-zero idle CPU; no periodic work except trim | 65 MiB idle, 103 MiB peak |
| Resources | Every container requests the memory and CPU of its idle use in the acceptance run, rounded up to 8 MiB and 10m; no container has a CPU limit; the driver container has no memory limit, since an OOM kill would cut every volume's I/O; each sidecar has a memory limit of twice its peak in the acceptance run; the pod is `system-node-critical` | Idle: driver 31 MiB, provisioner 12, resizer 10, snapshotter 9, registrar 5; every container at most 4m CPU. Peak: provisioner 21 MiB, resizer 17, snapshotter 12, registrar 8 |
| Build | One command, from a clean checkout, in ≤ 80 seconds uncached | 64 s on the CI runner |
| Unit tests | One command, no cluster, no root, ≤ 13 seconds | 10.2 s on the CI runner |
| Acceptance gate | One command, on one Talos VM, ≤ 21 minutes | 16 min 1 s |
| Docs | README, SPEC, CHANGELOG, SECURITY, CONTRIBUTING; another file only when one of these cannot hold it | |

## Non-goals

- Multi-node clusters, replication, shared storage.
- The backup system itself. The driver only provides snapshots for it.
- arm64 and other architectures.
- A metrics endpoint of the driver's own, and its own Kubernetes events. The driver logs and answers kubelet's CSI call
  for volume stats, which kubelet publishes; the standard sidecars put events on claims and snapshots.

## Target environment

- One-node Talos Linux cluster on amd64, with one disk.
- The latest stable Talos and Kubernetes releases at release time. Each release is tested on them.
- The VolumeSnapshot CRDs and snapshot-controller are present. The project ships an optional bundle that installs
  them for clusters that have none.
- The driver's namespace allows privileged pods.

## Names

| Object | Name |
| --- | --- |
| CSI driver | `qcow2.csi.hannut.github.io` |
| Namespace | `qcow2-csi` |
| StorageClass | `qcow2` |
| VolumeSnapshotClass | `qcow2` |
| Node label | `qcow2.csi.hannut.github.io/node=true` |

## Storage

- Volumes and snapshots are qcow2 image files in one folder on Talos's EPHEMERAL partition (under `/var`).
- Install requires no partitioning, no extra disk, and no volume manager. The Talos machine config changes needed,
  if any, are one documented patch applied with `talosctl patch machineconfig`.
- Every volume and snapshot is an ordinary qcow2 file that standard qemu tools can read and copy out.

## CSI capabilities

| Capability | Requirement |
| --- | --- |
| Volume modes | Filesystem (XFS) and Block |
| Volume size | Whole MiB, at least the request; a request whose limit leaves no such size is refused |
| Minimum Filesystem volume size | 300 MiB (requests below this are rounded up) |
| Sector size | 4096 bytes; a volume holding an XFS made with smaller sectors is served with that XFS's sector size |
| Access modes | ReadWriteOnce, ReadWriteOncePod; read-only mounts allowed |
| Writers | One qemu-storage-daemon writes each image; pods on the node share a ReadWriteOnce volume as Kubernetes defines, ReadWriteOncePod gives one pod |
| Provisioning | Dynamic, thin |
| Expansion | Online, by raising the claim's request; shrinking is refused |
| Volume stats | `NodeGetVolumeStats`: total, used and available bytes and inodes of a Filesystem volume, as its pod sees them; the size alone of a Block volume; `NotFound` for a volume not mounted at the path |
| Snapshots | Standard VolumeSnapshot API, taken while the app runs |
| Restore | PVC with a VolumeSnapshot `dataSource`, same size or larger |
| Clones | PVC with a PVC `dataSource`, same size or larger |
| Topology | One node, selected by a node label |
| Binding | StorageClass `volumeBindingMode: WaitForFirstConsumer`, `allowVolumeExpansion: true` |

Install creates a `CSIDriver`, the driver workload, one StorageClass and one VolumeSnapshotClass. The VolumeSnapshotClass
carries the label Velero uses to pick it. The StorageClass and VolumeSnapshotClass take no required parameters.

## Guarantees

- **Snapshot consistency:** a Filesystem volume is frozen for the snapshot, so the snapshot is filesystem-consistent.
  A Block volume's snapshot is crash-consistent.
- **Snapshot cost:** snapshots, restores and clones are near-instant. They share data with their source until either
  side is written.
- **Thin provisioning:** the pod sees the requested size; the image file holds only the data written. Space is not
  reserved: the operator sizes the disk.
- **Space reclaim:** space freed inside a Filesystem volume returns to the host by a periodic trim (default every 24h,
  configurable). Block volumes return space when their user discards it.
- **Driver restart or upgrade:** I/O pauses for about a second; mounts stay in place; no app restarts.
- **Node shutdown and reboot:** the node plugin and its registrar stay in service until every volume is unstaged,
  however late in the shutdown kubelet unstages it; every volume is released cleanly before storage goes away and all
  data survives a reboot.
- **Full EPHEMERAL:** a write that cannot be stored fails with an I/O error to the app. No other volume, snapshot or
  data already written is damaged.
- **Failed operations:** a stage that fails undoes itself, so the volume can still be deleted.
- **Deletion safety:** deleting a volume that is still staged is refused with `FailedPrecondition`. Deleting a
  volume or snapshot never removes data that another volume, snapshot or clone still depends on.
- **Uninstall:** removing the driver deletes no data.

## Security

- The driver may run privileged, on the host network, with access to host devices. This is stated in the docs.
- No telemetry and no outside calls.
- Vulnerabilities are reported privately and answered within 14 days. Fixes ship in a new patch release of the newest
  version only. Released images are never rebuilt or retagged.

## Install, upgrade, uninstall

- **Install:**
  1. Label the node.
  2. Apply the Talos patch.
  3. Apply the snapshot bundle, only if needed.
  4. Apply the driver bundle.
  5. Check that the driver pod is Running.
- **Customization:** images and settings can be overridden with kustomize.
- **Upgrade:** apply the new release's manifests the same way. The new driver pulls its images while the old one
  serves, then takes over. The guarantee for driver restart holds.
- **Uninstall:**
  1. Delete the unwanted claims and snapshots while the driver runs.
  2. Delete the pods that use the remaining volumes.
  3. To free the space, delete the store folder.
  4. Delete the driver bundle and the node label.
  5. Remove the Talos patch.
- Before 1.0 there is no compatibility promise between minor releases. A minor release that changes the manifests or
  the on-disk store says how to move in its changelog.

## Acceptance

Before each release, all of these pass on the target environment:

1. csi-sanity.
2. The Kubernetes external storage test suite with 0 failures.
3. A volume written and read back, in both modes.
4. A snapshot taken under a running writer, restored and compared.
5. A clone, compared with its source.
6. A driver restart and an upgrade under a running writer, with no I/O errors in the writer.
7. A node reboot, with data intact afterwards.
8. A trim that returns space to the host.
9. An online expansion.
10. EPHEMERAL filled: the writer gets I/O errors, and other volumes stay intact.
11. Kubelet's `kubelet_volume_stats_*` metrics of a mounted volume, in both modes; a Filesystem volume's bytes and inodes
    follow what is written to it.

## Releases

- License: Apache-2.0.
- SemVer; changelog in Keep a Changelog format.
- Each release carries SBOMs, build provenance, `SHA256SUMS`, and the licence texts and source of everything in its
  images. Published releases are immutable.

