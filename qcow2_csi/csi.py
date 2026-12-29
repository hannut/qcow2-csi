# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Hannu Teulahti

"""CSI Identity, Controller and Node services for one node."""

import functools
import logging
import os
import subprocess
from collections.abc import Callable, Sequence
from contextlib import nullcontext
from pathlib import Path
from typing import override

import grpc

from . import kernel
from .driver import Driver, InUseError
from .gen import csi_pb2 as pb
from .gen import csi_pb2_grpc as rpc
from .store import MIB, round_mib, valid_id, virtual_size

log = logging.getLogger(__name__)

DRIVER = "qcow2.csi.hannut.github.io"
VERSION = "0.2.1"
TOPOLOGY = {DRIVER + "/node": "true"}
MIN_FS_SIZE = 300 * MIB
Mode = pb.VolumeCapability.AccessMode.Mode
MODES = {
    Mode.SINGLE_NODE_WRITER,
    Mode.SINGLE_NODE_READER_ONLY,
    Mode.SINGLE_NODE_SINGLE_WRITER,
    Mode.SINGLE_NODE_MULTI_WRITER,
}
# Kubelet makes these calls for every mounted volume about once a minute, so only their failures are logged.
POLLED = {"NodeGetCapabilities", "NodeGetVolumeStats"}
C = grpc.StatusCode


class CsiError(Exception):
    def __init__(self, code: grpc.StatusCode, message: str) -> None:
        super().__init__(message)
        self.code = code


type Handler[S, Req, Resp] = Callable[[S, Req, grpc.ServicerContext], Resp]


def rpc_method[S: Service, Req, Resp](
    fn: Callable[[S, Req], Resp],
) -> Handler[S, Req, Resp]:
    """Log the call, run it under the driver lock, and map failures to gRPC status codes."""

    @functools.wraps(fn)
    def wrapper(self: S, request: Req, context: grpc.ServicerContext) -> Resp:
        if wrapper.__name__ not in POLLED:
            log.info("%s %s", wrapper.__name__, " ".join(str(request).split()))
        try:
            with self.driver.lock:
                return fn(self, request)
        except CsiError as e:
            log.warning("%s: %s %s", wrapper.__name__, e.code.name, e)
            context.abort(e.code, str(e))
        except InUseError as e:
            log.warning("%s: %s", wrapper.__name__, e)
            context.abort(C.FAILED_PRECONDITION, str(e))
        except Exception as e:
            log.exception("%s failed", wrapper.__name__)
            context.abort(C.INTERNAL, f"{type(e).__name__}: {e}")

    return wrapper


def need[T](value: T, what: str) -> T:
    if not value:
        raise CsiError(C.INVALID_ARGUMENT, f"{what} missing")
    return value


def known_id(value: str, what: str) -> str:
    """Return a required ID; one the driver could never have made is not found."""
    if not valid_id(need(value, f"{what} ID")):
        raise CsiError(C.NOT_FOUND, f"{what} {value} not found")
    return value


def new_id(value: str) -> str:
    if not valid_id(need(value, "name")):
        raise CsiError(
            C.INVALID_ARGUMENT,
            f"name {value} is not 1-128 characters of A-Z a-z 0-9 . _ -"
            " starting with a letter or digit",
        )
    return value


def is_block(caps: Sequence[pb.VolumeCapability]) -> bool:
    """Return True for Block, False for Filesystem; refuse capabilities the driver does not serve."""
    for cap in caps:
        if cap.access_mode.mode not in MODES:
            raise CsiError(
                C.INVALID_ARGUMENT,
                f"access mode {Mode.Name(cap.access_mode.mode)} not supported",
            )
        if cap.HasField("mount") and cap.mount.fs_type not in {"", "xfs"}:
            raise CsiError(
                C.INVALID_ARGUMENT,
                f"filesystem {cap.mount.fs_type} not supported, only xfs",
            )
        if not cap.HasField("mount") and not cap.HasField("block"):
            raise CsiError(C.INVALID_ARGUMENT, "access type missing")
    blocks = {cap.HasField("block") for cap in caps}
    if len(blocks) != 1:
        raise CsiError(
            C.INVALID_ARGUMENT, "volume capabilities need exactly one access type"
        )
    return blocks.pop()


def existing(path: Path, what: str) -> Path:
    if not path.exists():
        raise CsiError(C.NOT_FOUND, f"{what} {path.stem} not found")
    return path


def sized(required: int, minimum: int, limit: int) -> int:
    """Return the smallest size of whole MiB that is at least required and minimum; refuse one above the limit."""
    least = max(required, minimum)
    size = round_mib(least)
    if limit and size > limit:
        raise CsiError(
            C.OUT_OF_RANGE, f"no size of whole MiB from {least} to {limit} bytes"
        )
    return size


class Service:
    def __init__(self, driver: Driver) -> None:
        self.driver = driver
        self.store = driver.store


class Identity(rpc.IdentityServicer, Service):
    @override
    def GetPluginInfo(
        self, request: pb.GetPluginInfoRequest, context: grpc.ServicerContext
    ) -> pb.GetPluginInfoResponse:
        return pb.GetPluginInfoResponse(name=DRIVER, vendor_version=VERSION)

    @override
    def GetPluginCapabilities(
        self, request: pb.GetPluginCapabilitiesRequest, context: grpc.ServicerContext
    ) -> pb.GetPluginCapabilitiesResponse:
        service = pb.PluginCapability.Service
        return pb.GetPluginCapabilitiesResponse(
            capabilities=[
                pb.PluginCapability(service=service(type=service.CONTROLLER_SERVICE)),
                pb.PluginCapability(
                    service=service(type=service.VOLUME_ACCESSIBILITY_CONSTRAINTS)
                ),
                pb.PluginCapability(
                    volume_expansion=pb.PluginCapability.VolumeExpansion(
                        type=pb.PluginCapability.VolumeExpansion.ONLINE
                    )
                ),
            ]
        )

    @override
    def Probe(
        self, request: pb.ProbeRequest, context: grpc.ServicerContext
    ) -> pb.ProbeResponse:
        return pb.ProbeResponse()


class Controller(rpc.ControllerServicer, Service):
    def _source(self, source: pb.VolumeContentSource) -> Path:
        if source.HasField("snapshot"):
            return existing(
                self.store.snapshot(known_id(source.snapshot.snapshot_id, "snapshot")),
                "snapshot",
            )
        return existing(
            self.store.volume(known_id(source.volume.volume_id, "source volume")),
            "volume",
        )

    @override
    @rpc_method
    def CreateVolume(self, request: pb.CreateVolumeRequest) -> pb.CreateVolumeResponse:
        name = new_id(request.name)
        block = is_block(need(request.volume_capabilities, "volume capabilities"))
        required, limit = (
            request.capacity_range.required_bytes,
            request.capacity_range.limit_bytes,
        )
        size = sized(required, MIB if block else MIN_FS_SIZE, limit)
        has_source = request.HasField("volume_content_source")
        source = request.volume_content_source
        path = self.store.volume(name)
        if path.exists():
            size = virtual_size(path)
            if size < required or (limit and size > limit):
                raise CsiError(
                    C.ALREADY_EXISTS, f"volume {name} exists with {size} bytes"
                )
        elif has_source:
            source_path = self._source(source)
            source_size = virtual_size(source_path)
            if limit and source_size > limit:
                raise CsiError(
                    C.OUT_OF_RANGE,
                    f"source is {source_size} bytes, above the limit {limit}",
                )
            size = max(size, source_size)
            with (
                self.driver.quiesced(source.volume.volume_id)
                if source.HasField("volume")
                else nullcontext()
            ):
                self.store.clone(source_path, path, size)
        else:
            self.store.create(path, size)
        return pb.CreateVolumeResponse(
            volume=pb.Volume(
                volume_id=name,
                capacity_bytes=size,
                content_source=source if has_source else None,
                accessible_topology=[pb.Topology(segments=TOPOLOGY)],
            )
        )

    @override
    @rpc_method
    def DeleteVolume(self, request: pb.DeleteVolumeRequest) -> pb.DeleteVolumeResponse:
        vid = need(request.volume_id, "volume ID")
        if valid_id(vid):
            if vid in kernel.staged():
                raise CsiError(C.FAILED_PRECONDITION, f"volume {vid} is staged")
            self.store.volume(vid).unlink(missing_ok=True)
        return pb.DeleteVolumeResponse()

    @override
    @rpc_method
    def ValidateVolumeCapabilities(
        self, request: pb.ValidateVolumeCapabilitiesRequest
    ) -> pb.ValidateVolumeCapabilitiesResponse:
        vid = known_id(request.volume_id, "volume")
        caps = need(request.volume_capabilities, "volume capabilities")
        existing(self.store.volume(vid), "volume")
        try:
            is_block(caps)
        except CsiError as e:
            return pb.ValidateVolumeCapabilitiesResponse(message=str(e))
        return pb.ValidateVolumeCapabilitiesResponse(
            confirmed=pb.ValidateVolumeCapabilitiesResponse.Confirmed(
                volume_context=request.volume_context,
                volume_capabilities=caps,
                parameters=request.parameters,
            )
        )

    @override
    @rpc_method
    def ControllerGetCapabilities(
        self, request: pb.ControllerGetCapabilitiesRequest
    ) -> pb.ControllerGetCapabilitiesResponse:
        cap = pb.ControllerServiceCapability
        types = [
            cap.RPC.CREATE_DELETE_VOLUME,
            cap.RPC.CREATE_DELETE_SNAPSHOT,
            cap.RPC.CLONE_VOLUME,
            cap.RPC.EXPAND_VOLUME,
            cap.RPC.SINGLE_NODE_MULTI_WRITER,
        ]
        return pb.ControllerGetCapabilitiesResponse(
            capabilities=[cap(rpc=cap.RPC(type=t)) for t in types]
        )

    def _snapshot(self, sid: str, path: Path) -> pb.CreateSnapshotResponse:
        created = path.stat().st_mtime_ns
        return pb.CreateSnapshotResponse(
            snapshot=pb.Snapshot(
                snapshot_id=sid,
                source_volume_id=self.store.source_of(path),
                size_bytes=virtual_size(path),
                ready_to_use=True,
                creation_time={"seconds": created // 10**9, "nanos": created % 10**9},
            )
        )

    @override
    @rpc_method
    def CreateSnapshot(
        self, request: pb.CreateSnapshotRequest
    ) -> pb.CreateSnapshotResponse:
        sid = new_id(request.name)
        vid = need(request.source_volume_id, "source volume ID")
        path = self.store.snapshot(sid)
        if path.exists():
            if self.store.source_of(path) != vid:
                raise CsiError(
                    C.ALREADY_EXISTS, f"snapshot {sid} exists for another volume"
                )
            return self._snapshot(sid, path)
        source = existing(self.store.volume(known_id(vid, "volume")), "volume")
        with self.driver.quiesced(vid):
            self.store.capture(source, path, vid)
        return self._snapshot(sid, path)

    @override
    @rpc_method
    def DeleteSnapshot(
        self, request: pb.DeleteSnapshotRequest
    ) -> pb.DeleteSnapshotResponse:
        sid = need(request.snapshot_id, "snapshot ID")
        if valid_id(sid):
            self.store.snapshot(sid).unlink(missing_ok=True)
        return pb.DeleteSnapshotResponse()

    @override
    @rpc_method
    def ControllerExpandVolume(
        self, request: pb.ControllerExpandVolumeRequest
    ) -> pb.ControllerExpandVolumeResponse:
        vid = known_id(request.volume_id, "volume")
        path = existing(self.store.volume(vid), "volume")
        size = sized(
            need(request.capacity_range.required_bytes, "required bytes"),
            0,
            request.capacity_range.limit_bytes,
        )
        current = virtual_size(path)
        if size < current:
            raise CsiError(
                C.OUT_OF_RANGE, f"volume {vid} is {current} bytes; shrinking is refused"
            )
        # A staged volume grows again: a failed earlier try may have grown only the image.
        if size > current or vid in kernel.staged():
            self.driver.grow(vid, size)
        block = request.volume_capability.HasField("block")
        return pb.ControllerExpandVolumeResponse(
            capacity_bytes=size, node_expansion_required=not block
        )


def format_if_blank(dev: str) -> None:
    """Format a device whose first MiB is all zeros; refuse one that holds anything but XFS there."""
    with Path(dev).open("rb") as f:
        head = f.read(MIB)
    if head.startswith(b"XFSB"):
        return
    if head.count(0) != len(head):
        raise CsiError(C.FAILED_PRECONDITION, f"{dev} holds data that is not XFS")
    run("mkfs.xfs", "-q", dev)


def run(*args: str) -> None:
    """Run a program; what it writes to stderr goes to the driver's log."""
    subprocess.run(args, check=True, stdout=subprocess.DEVNULL)  # noqa: S603 - fixed programs


class Node(rpc.NodeServicer, Service):
    @override
    @rpc_method
    def NodeStageVolume(
        self, request: pb.NodeStageVolumeRequest
    ) -> pb.NodeStageVolumeResponse:
        vid = known_id(request.volume_id, "volume")
        staging = need(request.staging_target_path, "staging target path")
        block = is_block([need(request.volume_capability, "volume capability")])
        existing(self.store.volume(vid), "volume")
        dev = (
            kernel.staged()[vid][0]
            if vid in kernel.staged()
            else self.driver.attach(vid)
        )
        if block or staging in kernel.mounts():
            return pb.NodeStageVolumeResponse()
        try:
            format_if_blank(dev)
            kernel.mount(dev, staging, "xfs", 0, "nouuid")
            # A restore or clone larger than its source carries the source's smaller filesystem.
            run("xfs_growfs", staging)
        except BaseException:
            if staging in kernel.mounts():
                kernel.umount(staging)
            self.driver.detach(vid)
            raise
        return pb.NodeStageVolumeResponse()

    @override
    @rpc_method
    def NodeUnstageVolume(
        self, request: pb.NodeUnstageVolumeRequest
    ) -> pb.NodeUnstageVolumeResponse:
        vid = known_id(request.volume_id, "volume")
        staging = need(request.staging_target_path, "staging target path")
        if staging in kernel.mounts():
            kernel.umount(staging)
        self.driver.detach(vid)
        return pb.NodeUnstageVolumeResponse()

    @override
    @rpc_method
    def NodePublishVolume(
        self, request: pb.NodePublishVolumeRequest
    ) -> pb.NodePublishVolumeResponse:
        vid = known_id(request.volume_id, "volume")
        target = Path(need(request.target_path, "target path"))
        staging = need(request.staging_target_path, "staging target path")
        block = is_block([need(request.volume_capability, "volume capability")])
        existing(self.store.volume(vid), "volume")
        mounts = kernel.mounts()
        if vid not in kernel.staged() or (not block and staging not in mounts):
            raise CsiError(C.FAILED_PRECONDITION, f"volume {vid} is not staged")
        if str(target) in mounts:
            return pb.NodePublishVolumeResponse()
        dev = kernel.staged()[vid][0]
        single = (
            request.volume_capability.access_mode.mode == Mode.SINGLE_NODE_SINGLE_WRITER
        )
        other = [p for p, s in mounts.items() if s == dev and p != staging]
        if single and other:
            raise CsiError(
                C.FAILED_PRECONDITION, f"volume {vid} is published at {other[0]}"
            )
        if block:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.touch()
            kernel.bind(dev, str(target), readonly=request.readonly)
        else:
            target.mkdir(parents=True, exist_ok=True)
            kernel.bind(staging, str(target), readonly=request.readonly)
        return pb.NodePublishVolumeResponse()

    @override
    @rpc_method
    def NodeUnpublishVolume(
        self, request: pb.NodeUnpublishVolumeRequest
    ) -> pb.NodeUnpublishVolumeResponse:
        known_id(request.volume_id, "volume")
        target = Path(need(request.target_path, "target path"))
        if str(target) in kernel.mounts():
            kernel.umount(str(target))
        if target.is_dir():
            target.rmdir()
        else:
            target.unlink(missing_ok=True)
        return pb.NodeUnpublishVolumeResponse()

    @override
    @rpc_method
    def NodeExpandVolume(
        self, request: pb.NodeExpandVolumeRequest
    ) -> pb.NodeExpandVolumeResponse:
        vid = known_id(request.volume_id, "volume")
        path = need(request.volume_path, "volume path")
        image = existing(self.store.volume(vid), "volume")
        if vid not in kernel.staged():
            raise CsiError(C.FAILED_PRECONDITION, f"volume {vid} is not staged")
        mounts = kernel.mounts()
        if not Path(path).exists():
            raise CsiError(C.NOT_FOUND, f"volume path {path} not found")
        if not request.volume_capability.HasField("block") and path in mounts:
            run("xfs_growfs", path)
        return pb.NodeExpandVolumeResponse(capacity_bytes=virtual_size(image))

    @override
    @rpc_method
    def NodeGetVolumeStats(
        self, request: pb.NodeGetVolumeStatsRequest
    ) -> pb.NodeGetVolumeStatsResponse:
        vid = known_id(request.volume_id, "volume")
        path = need(request.volume_path, "volume path")
        image = existing(self.store.volume(vid), "volume")
        dev = kernel.staged().get(vid, (None, None))[0]
        if dev is None or kernel.mounts().get(path) != dev:
            raise CsiError(C.NOT_FOUND, f"volume {vid} is not mounted at {path}")
        usage = pb.VolumeUsage
        if not Path(path).is_dir():
            # What a Block volume's user has in use is known to that user alone.
            return pb.NodeGetVolumeStatsResponse(
                usage=[usage(unit=usage.BYTES, total=virtual_size(image))]
            )
        fs = os.statvfs(path)
        return pb.NodeGetVolumeStatsResponse(
            usage=[
                usage(
                    unit=usage.BYTES,
                    total=fs.f_blocks * fs.f_frsize,
                    used=(fs.f_blocks - fs.f_bfree) * fs.f_frsize,
                    available=fs.f_bavail * fs.f_frsize,
                ),
                usage(
                    unit=usage.INODES,
                    total=fs.f_files,
                    used=fs.f_files - fs.f_ffree,
                    available=fs.f_favail,
                ),
            ]
        )

    @override
    @rpc_method
    def NodeGetCapabilities(
        self, request: pb.NodeGetCapabilitiesRequest
    ) -> pb.NodeGetCapabilitiesResponse:
        cap = pb.NodeServiceCapability
        types = [
            cap.RPC.STAGE_UNSTAGE_VOLUME,
            cap.RPC.GET_VOLUME_STATS,
            cap.RPC.EXPAND_VOLUME,
            cap.RPC.SINGLE_NODE_MULTI_WRITER,
        ]
        return pb.NodeGetCapabilitiesResponse(
            capabilities=[cap(rpc=cap.RPC(type=t)) for t in types]
        )

    @override
    def NodeGetInfo(
        self, request: pb.NodeGetInfoRequest, context: grpc.ServicerContext
    ) -> pb.NodeGetInfoResponse:
        return pb.NodeGetInfoResponse(
            node_id=self.driver.node_id,
            accessible_topology=pb.Topology(segments=TOPOLOGY),
        )
