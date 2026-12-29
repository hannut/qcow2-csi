# qcow2-csi

A CSI driver for a one-node Talos Linux cluster on one disk. Each volume and snapshot is a qcow2 image file in
`/var/mnt/qcow2-csi` on Talos's EPHEMERAL partition. It needs no extra disk, partition or volume manager.
`SPEC.md` is the specification; this file says how the driver meets it.

Tested on Talos Linux v1.15.0 with Kubernetes v1.38.0, amd64, one node.

Before 1.0 there are no compatibility guarantees: a minor release may change the manifests or the on-disk store, and
its changelog entry says how to move.

## Install

From a checkout of a release tag (releases: <https://github.com/hannut/qcow2-csi/releases>):

```sh
git clone --depth 1 --branch v0.2.1 https://github.com/hannut/qcow2-csi && cd qcow2-csi
```

1. Label the node: `kubectl label node NODE qcow2.csi.hannut.github.io/node=true`
2. Apply the Talos patch: `talosctl -n NODE patch machineconfig --patch @deploy/talos-patch.yaml`
3. Only if the cluster has no VolumeSnapshot CRDs and snapshot-controller: `kubectl apply -k deploy/snapshot`
4. Apply the driver bundle: `kubectl apply -k deploy/driver`
5. Check that the driver pod is Running: `kubectl -n qcow2-csi get pods`

The Talos patch creates the store folder (a `UserVolumeConfig` directory volume, `/var/mnt/qcow2-csi`) and loads the
`nbd` kernel module (`KernelModuleConfig`). It applies without a reboot.

The driver bundle creates the namespace `qcow2-csi` (privileged pods allowed), the `CSIDriver`
`qcow2.csi.hannut.github.io`, the DaemonSet `qcow2-csi` with its service account and RBAC, the StorageClass `qcow2` and
the VolumeSnapshotClass `qcow2` (labelled `velero.io/csi-volumesnapshot-class: "true"`). Neither class takes parameters.
Every container requests CPU and memory; no container has a CPU limit, and only the sidecars have a memory limit, since
an OOM kill of the driver would cut every volume's I/O.

## Customization

Overlay `deploy/driver` with kustomize. Images change with `images:`. The one setting is the trim interval, the
`TRIM_INTERVAL` environment variable of the `driver` container (a duration such as `24h`, `90m`, `300s`; default `24h`).

## Upgrade

Apply the new release's `deploy/driver` the same way. The DaemonSet rolls with `maxSurge: 1`: the new pod pulls its
images and starts while the old pod serves; when the old driver exits, the new one takes over its volumes. I/O pauses
for about a second and mounts stay in place.

## Uninstall

1. Delete the unwanted claims and snapshots while the driver runs.
2. Delete the pods that use the remaining volumes.
3. To free the space, delete the store folder's contents:
   `kubectl debug -n qcow2-csi node/NODE --profile=sysadmin --image=busybox -- rm -rf /host/var/mnt/qcow2-csi/volumes /host/var/mnt/qcow2-csi/snapshots`
4. Delete the driver bundle (`kubectl delete -k deploy/driver`) and the node label.
5. Remove the Talos patch: `talosctl -n NODE patch machineconfig --patch @deploy/talos-unpatch.yaml`

Removing the driver deletes no data: the image files stay until step 3.

## How it works

One DaemonSet pod runs the driver (controller and node service in one process) and the standard sidecars
external-provisioner, external-snapshotter, external-resizer and node-driver-registrar.

- **Store:** `/var/mnt/qcow2-csi/volumes/VOLUME_ID.qcow2` and `/var/mnt/qcow2-csi/snapshots/SNAPSHOT_ID.qcow2`. A
  snapshot records its source volume in the extended attribute `user.qcow2-csi.source`. Every file is a standalone
  qcow2 image with no backing file, readable and copyable with `qemu-img`.
- **Provisioning:** `qemu-img create -f qcow2`, thin. Filesystem volumes are at least 300 MiB; sizes round up to whole
  MiB, and a request whose limit is below the rounded size fails with `OutOfRange`. A file is built under a temporary
  name and renamed into place, so a failed create leaves nothing behind.
- **Snapshots, restores and clones:** a reflink copy of the image file (`FICLONE` on EPHEMERAL's XFS). The copy is
  near-instant and shares extents with its source until either side is written; deleting either file never touches
  the other's data. A restore or clone larger than its source is grown with `qemu-img resize`.
- **Serving a volume:** the driver runs one `qemu-storage-daemon`, which opens each staged image (O_DIRECT, Linux AIO,
  discard and zero detection passed through) and exports it over NBD on a Unix socket. The driver connects the kernel
  `nbd` device to that export through nbd's netlink interface, and puts a device-mapper linear device on top. The
  device has 4096-byte sectors, so new filesystems match 4096-byte disks; an image that starts with an XFS made with
  smaller sectors gets that sector size, since XFS refuses a device with larger sectors than its own. The
  device-mapper device is what kubelet sees: it is formatted XFS and mounted at the staging path (Filesystem mode) or
  bind-mounted to the pod's device path (Block mode). Clones and restores share their source's XFS UUID, so XFS mounts
  use `nouuid`.
- **Consistent snapshots:** with the volume staged, the driver suspends its device-mapper device (which freezes a
  mounted XFS and waits for in-flight I/O), flushes the nbd device so the daemon writes out its qcow2 metadata,
  reflinks the file and resumes. A Filesystem snapshot is filesystem-consistent; a Block snapshot is crash-consistent.
- **Online expansion:** `block_resize` in the daemon, the new size on the nbd device (netlink reconfigure) and a new
  device-mapper table; then `xfs_growfs` for Filesystem volumes. Unstaged volumes grow with `qemu-img resize`. A
  retry on a staged volume runs every step again, so an expansion that stopped partway finishes.
  Shrinking is refused.
- **Unstaging:** the driver unmounts the staging path and asks device-mapper to remove the device at its last close,
  since udev opens a device for a moment after an unmount; the kernel reports the removal as a uevent. A device still
  open 5 seconds later stays, and the unstage fails with `FailedPrecondition`.
- **Volume stats:** kubelet asks for each mounted volume's stats about once a minute and publishes them as its
  `kubelet_volume_stats_*` metrics, labelled with the claim. For a Filesystem volume the driver answers with the bytes
  and inodes `statvfs` gives at the path kubelet names. XFS allocates inodes from free space, so their total falls as
  the volume fills. For a Block volume it answers with the size alone, since only the volume's user knows what is in
  use; kubelet then publishes 0 for the other figures. A volume not mounted at the path is `NotFound`. These calls are
  logged only when they fail.
- **Trim:** every `TRIM_INTERVAL` the driver runs `FITRIM` on each staged Filesystem volume. The discards reach the
  daemon, which punches holes in the image file. Block volumes discard through their own user.
- **Deletion safety:** a volume with a device-mapper device (staged) cannot be deleted (`FailedPrecondition`). Images
  share data only through reflinks, which the filesystem reference-counts.
- **Driver restart and upgrade:** a driver holds an exclusive lock on `/var/mnt/qcow2-csi/lock` while it serves. A
  replacement driver holds `/var/mnt/qcow2-csi/takeover` locked while it waits for the lock, and connects to the
  serving driver's socket `/var/mnt/qcow2-csi/takeover.sock` to wake it. The old driver suspends every device-mapper
  device (in-flight I/O completes), shuts down the nbd sockets, resumes the devices and stops the daemon. New I/O then
  waits in the kernel nbd driver for a new connection (up to 60 seconds). The next driver gets the lock, starts its
  daemon, finds the staged volumes from their device-mapper devices (named `qcow2-csi-` and a hash of the volume ID,
  with the volume ID as UUID) and hands each nbd device a new socket. No request is lost, so writers see no errors.
  The sidecars reach only the driver of their own pod, over a socket in the pod. The new registrar registers with
  kubelet after the old one has removed the registration, and kubelet can unstage volumes even when the node shuts down
  right after an upgrade.
- **Node shutdown and reboot:** the pod is `system-node-critical`. The `preStop` hook of the driver and
  node-driver-registrar calls the driver's HTTP wait endpoint on port 9808, which returns only when no volume is staged
  or a replacement driver is taking over; the driver also waits for that condition on SIGTERM before it stops serving.
  Each unstage and each replacement's announcement wakes the wait; the pod's termination grace period bounds it.
  Kubelet can therefore unstage every volume, including a pod killed at the end of the shutdown window, before the
  registrar deregisters the driver or the driver exits. After a reboot nothing is staged and kubelet stages each volume
  again.
- **Full EPHEMERAL:** a write the daemon cannot store returns an I/O error to the writer. Other images are separate
  files and are not touched.
- **Failed operations:** a stage that fails undoes each step it took, in reverse.

## Security

The driver container runs privileged with `/dev`, `/sys`, kubelet's directory and the store folder from the host: it
creates nbd and device-mapper devices, formats and mounts filesystems. It makes no network calls and sends no
telemetry. Reporting vulnerabilities: `SECURITY.md`.

## Dependencies

| Dependency | Why |
| --- | --- |
| `grpcio` | gRPC server for the CSI API |
| `protobuf` | CSI message types |
| `grpcio-tools` (development only) | generates the CSI message code from `csi.proto` |
| `pytest` (development only) | runs the unit tests |
| `hypothesis` (development only) | property tests for the driver's pure logic |
| `coverage` (development only) | measures line and branch coverage of the unit tests |
| `mutmut` (development only) | mutation tests: finds code the tests run but do not check |
| `types-grpcio`, `types-protobuf` (development only) | type stubs, so ty checks the driver's use of gRPC and protobuf |
| `ruff`, `ty`, `vulture`, `deptry`, `typos`, `hadolint-py`, `prek` (development only) | the gate's checkers and its runner, pinned by `uv.lock` |
| QEMU (`qemu-storage-daemon`, `qemu-img`, from Debian) | reads and writes qcow2 and serves it over NBD |
| xfsprogs (`mkfs.xfs`, `xfs_growfs`, from Debian) | formats and grows Filesystem volumes |
| CPython (uv-managed) | runs the driver |

## Build and test

- Image: `podman build -t qcow2-csi .`
- Gate (no cluster, no root; needs uv, podman, kustomize, kubeconform, yq, curl and Node.js; the image check also trivy):
  `uv run --locked prek run --all-files`. The checkers are pinned by `uv.lock` and `prek.toml`, installed once per
  machine, and moved by Renovate. Once per clone, `uv run prek install -t pre-commit -t commit-msg` runs the gate on
  each commit and checks its message.

  | Check | Tool | Fails on |
  | --- | --- | --- |
  | Format | ruff format | Any file it would change |
  | Lint | ruff check, every rule | Any finding |
  | Fixed waits | ruff TID251 (`time.sleep`, `asyncio.sleep`); `fixed-sleep` hook in shell, YAML and Containerfiles | A sleep for a set time instead of a wait on the event with a deadline; a needed one carries `# noqa: TID251 - <why>` or `allow-sleep: <why>` on its line, a keep-alive is `sleep infinity` |
  | Types | ty, every rule an error | Any finding |
  | Unit tests | pytest, hypothesis, in the Containerfile's `test` stage, which has the image's qemu-storage-daemon | A failure, or a run over SPEC.md's unit-test budget |
  | Coverage | coverage.py | Under 100% of lines and branches |
  | Dead code | vulture | Any unused code |
  | Dependencies | deptry | A dependency unused, missing or only transitive |
  | Known vulnerabilities | uv audit | Any advisory against `uv.lock` |
  | Spelling | typos | Any finding |
  | Outside calls | `outside-calls` hook | A floating version or a per-run release lookup (`@latest`, `releases/latest`, `imagePullPolicy: Always`) or kubeconform with its default or a remote schema location; a needed one carries `outside-calls: <why>` on its line |
  | Patterns | `ci/patterns.sh` | An AI co-author or assistance trailer, or a match of the maintainer's private patterns (`PRIVATE_PATTERNS`, one regular expression per line), in a tracked file or the commit message; a finding names the file and line, never the text |
  | Licence headers | `spdx` hook | A source file whose first lines lack `SPDX-License-Identifier: Apache-2.0` and `SPDX-FileCopyrightText`; Markdown, `LICENSE`, JSON, `uv.lock` and `.python-version` carry none |
  | Comments | aislop, AI-slop rules only | A comment that narrates or repeats the code, a banner, a swallowed exception |
  | Prose | Vale: write-good, proselint, `.vale/House` | Filler, hedging, clichés or padding in Markdown, comments and docstrings |
  | Commit messages | Vale: Commits, Kernel | A subject that is not `Area: imperative summary` within 72 characters, a body not wrapped at 72, filler |
  | Driver code size | `wc -l` | More lines in `qcow2_csi/` than SPEC.md's driver code budget, generated code excluded |
  | Containerfile | hadolint | Any finding |
  | Manifests | `ci/manifests.sh`: kustomize, kubeconform | A bundle in `deploy/` that does not build or fails the schemas of the Kubernetes release the acceptance gate runs |
  | Budgets | `ci/budgets.sh` | A driver bundle with other than one DaemonSet, or with a Deployment, StatefulSet, CRD or webhook; images other than the driver's and its four sidecars; a setting other than `TRIM_INTERVAL`; a container without CPU and memory requests or with a CPU limit, a memory limit on the driver or none on a sidecar, a pod not `system-node-critical`; a dependency in `pyproject.toml` the Dependencies table does not name; a Markdown file other than the five docs and the pull request template |
  | Image | `ci/image.sh`, trivy | An uncached build or a compressed image over SPEC.md's budgets; a shell, package manager or build tool in it; a driver that does not import; a fixable HIGH or CRITICAL vulnerability |

  The image check builds without cache, so it runs on demand and in CI when a push changes what the image is built
  from: `uv run --locked prek run --all-files --stage manual image`.

- Mutation tests, before each release: `uv run --locked prek run --all-files --stage manual mutmut`, in the `test` stage;
  mutates `csi.py`, `driver.py`, `qsd.py` and `store.py`, and fails on a mutant no test catches. `kernel.py` is
  the driver's own calls to the Linux kernel, not kernel code: the unit tests check it against prepared replies, and
  whether its calls and the start-up in `__main__.py` are right shows only on a real kernel, in the acceptance gate.
- The tests against those mutants, before each release: `uv run --locked prek run --all-files --stage manual kill-matrix`;
  fails on a test that catches none, and lists the tests that catch only mutants other tests also catch.
- Acceptance gate (creates a Talos VM in libvirt, runs SPEC's acceptance list, removes the VM; fails over SPEC.md's budget;
  each wait ends at its event or fails at its deadline): `test/acceptance.sh`
- Regenerate the CSI code after changing the CSI version: `uv run python ci/gen.py`

## CI and releases

`.github/workflows` serves GitHub and Forgejo alike. Each job runs in the Containerfile's base image with shell steps
and `actions/cache`, on the `ubuntu-latest` runner, as no step depends on its Ubuntu release; the tools it adds
are pinned by digest in `ci/tools.Containerfile`.

- `gate.yml`, on every branch push and pull request: each gate check as its own step, the image check when the push
  changes what the image is built from, Vale and the patterns check over the message of each commit the push or pull
  request adds, and gitleaks over those commits. A tag runs nothing, as its commit was checked on its branch. It
  caches what it downloads: the pinned tools, the test stage's layers, the manifests check's schemas, and the
  downloads of Python, uv, prek, npm, trivy and Vale.
- `release.yml`, on a `v*` tag: builds the image, its SPDX SBOM, the licence texts and the source of everything in the
  image (the Containerfile's `sources` stage) and `SHA256SUMS`. On GitHub it pushes the image to
  `ghcr.io/hannut/qcow2-csi`, attests the image's build provenance and SBOM and the files' provenance, and publishes them
  as a release. On Forgejo it pushes the image to each registry the `IMAGES` variable names. A run on a branch builds
  everything and publishes nothing.

Developed with AI assistance (Claude).

## License

Copyright 2026 Hannu Teulahti. Licensed under the Apache License 2.0, full text in `LICENSE`. Every source file starts
with its `SPDX-License-Identifier` and `SPDX-FileCopyrightText` lines. `qcow2_csi/gen/csi.proto` and the code generated
from it come from the CSI project and carry its copyright.
