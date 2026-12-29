# Changelog

All notable changes to qcow2-csi are listed here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and versions follow [SemVer](https://semver.org/).

## [Unreleased]

## [0.3.0] - 2026-12-29

### Added

- Volume stats: kubelet publishes the used, available and total bytes and inodes of each mounted Filesystem volume, and
  the size of each Block volume, as `kubelet_volume_stats_*`.

## [0.2.1] - 2026-12-24

### Added

- CSI driver for single-node Talos clusters: qcow2 image files on EPHEMERAL's XFS, served through
  qemu-storage-daemon, kernel nbd and device-mapper.
- Filesystem (XFS) and Block volumes; ReadWriteOnce and ReadWriteOncePod.
- Snapshots, restores and clones as reflink copies; filesystem-consistent snapshots of staged volumes.
- Online and offline expansion.
- Driver restart and upgrade without I/O errors in running pods.
- Trim of staged Filesystem volumes every `TRIM_INTERVAL` (default 24h).
- Driver bundle (`deploy/driver`), optional snapshot bundle (`deploy/snapshot`), Talos patch
  (`deploy/talos-patch.yaml`) and its removal (`deploy/talos-unpatch.yaml`).
- Node shutdown: the driver and node-driver-registrar keep serving until kubelet has unstaged every volume.
- Releases carry the image's SPDX SBOM, build provenance, `SHA256SUMS`, and the licence texts and source of everything
  in the image.
