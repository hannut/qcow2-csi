# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Hannu Teulahti
import logging
import os
import subprocess
from typing import Any, cast
lazy from pathlib import Path

import grpc
import pytest
from conftest import FakeKernel, header

from qcow2_csi import csi
from qcow2_csi.gen import csi_pb2 as pb
lazy from qcow2_csi.driver import Driver

MIB = 1 << 20
C = grpc.StatusCode
Mode = pb.VolumeCapability.AccessMode.Mode
FS = pb.VolumeCapability(mount={}, access_mode={"mode": Mode.SINGLE_NODE_WRITER})
BLOCK = pb.VolumeCapability(
    block={}, access_mode={"mode": Mode.SINGLE_NODE_SINGLE_WRITER}
)


class AbortedError(Exception):
    def __init__(self, code: grpc.StatusCode, details: str) -> None:
        super().__init__(details)
        self.code = code


class Context:
    def abort(self, code: grpc.StatusCode, details: str) -> None:
        raise AbortedError(code, details)


def call(service: object, method: str, **fields: object) -> Any:  # noqa: ANN401 - each method's response type
    handler = getattr(service, method)
    request = getattr(pb, method + "Request")(**fields)
    return handler(request, Context())


def refusal(
    service: object, method: str, **fields: object
) -> tuple[grpc.StatusCode, str]:
    with pytest.raises(AbortedError) as e:
        call(service, method, **fields)
    return e.value.code, str(e.value)


@pytest.fixture
def ctl(drv: Driver) -> csi.Controller:
    return csi.Controller(drv)


@pytest.fixture
def runs(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    """Record mkfs.xfs and xfs_growfs instead of running them."""
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(csi, "run", lambda *args: calls.append(args))
    return calls


@pytest.fixture
def node(
    drv: Driver, runs: list[tuple[str, ...]], monkeypatch: pytest.MonkeyPatch
) -> csi.Node:
    assert runs == []
    monkeypatch.setattr(csi, "format_if_blank", lambda _dev: None)
    return csi.Node(drv)


def create(
    ctl: csi.Controller,
    name: str,
    size: int = 0,
    cap: pb.VolumeCapability = FS,
    **kw: object,
) -> pb.Volume:
    response = call(
        ctl,
        "CreateVolume",
        name=name,
        capacity_range={"required_bytes": size},
        volume_capabilities=[cap],
        **kw,
    )
    return cast("pb.Volume", response.volume)


def test_identity(drv: Driver) -> None:
    ident = csi.Identity(drv)
    assert call(ident, "GetPluginInfo").name == "qcow2.csi.hannut.github.io"
    caps = call(ident, "GetPluginCapabilities").capabilities
    assert caps[2].volume_expansion.type == pb.PluginCapability.VolumeExpansion.ONLINE
    assert call(ident, "Probe") == pb.ProbeResponse()


def test_create_rounds_sizes(ctl: csi.Controller, k: FakeKernel) -> None:
    assert create(ctl, "fs", 1).capacity_bytes == 300 * MIB
    assert create(ctl, "blk", 1, BLOCK).capacity_bytes == MIB
    assert create(ctl, "big", 1000 * MIB + 1).capacity_bytes == 1001 * MIB
    vol = call(
        ctl,
        "CreateVolume",
        name="lim",
        capacity_range={"required_bytes": 299 * MIB + 1, "limit_bytes": 300 * MIB},
        volume_capabilities=[
            pb.VolumeCapability(mount={"fs_type": "xfs"}, access_mode=FS.access_mode)
        ],
    ).volume
    assert vol.capacity_bytes == 300 * MIB
    assert vol.accessible_topology[0].segments == csi.TOPOLOGY
    assert k.store.volume("big").read_bytes() == header(1001 * MIB)


def test_create_is_idempotent_by_name(ctl: csi.Controller) -> None:
    assert create(ctl, "pvc-1", 400 * MIB).capacity_bytes == 400 * MIB
    assert create(ctl, "a" * 128).volume_id == "a" * 128  # the longest CSI name
    assert create(ctl, "pvc-1", 400 * MIB).capacity_bytes == 400 * MIB
    assert refusal(
        ctl,
        "CreateVolume",
        name="pvc-1",
        capacity_range={"required_bytes": 800 * MIB},
        volume_capabilities=[FS],
    ) == (C.ALREADY_EXISTS, f"volume pvc-1 exists with {400 * MIB} bytes")


@pytest.mark.parametrize("name", ["a" * 129, "-a", "a/b", "../x"])
def test_create_refuses_bad_names(ctl: csi.Controller, name: str) -> None:
    assert refusal(ctl, "CreateVolume", name=name, volume_capabilities=[FS]) == (
        C.INVALID_ARGUMENT,
        f"name {name} is not 1-128 characters of A-Z a-z 0-9 . _ - starting with a letter or digit",
    )


def source(**fields: dict[str, str]) -> dict[str, object]:
    return {"volume_capabilities": [FS], "volume_content_source": fields}


@pytest.mark.parametrize(
    ("fields", "code", "message"),
    [
        ({"name": ""}, C.INVALID_ARGUMENT, "name missing"),
        ({}, C.INVALID_ARGUMENT, "volume capabilities missing"),
        (
            {
                "volume_capabilities": [FS],
                "capacity_range": {"limit_bytes": 100 * MIB},
            },
            C.OUT_OF_RANGE,
            f"no size of whole MiB from {300 * MIB} to {100 * MIB} bytes",
        ),
        (
            {
                "volume_capabilities": [BLOCK],
                "capacity_range": {
                    "required_bytes": 3 * MIB + 1,
                    "limit_bytes": 3 * MIB + 5,
                },
            },
            C.OUT_OF_RANGE,
            f"no size of whole MiB from {3 * MIB + 1} to {3 * MIB + 5} bytes",
        ),
        (
            {
                "volume_capabilities": [
                    pb.VolumeCapability(
                        mount={"fs_type": "ext4"}, access_mode=FS.access_mode
                    )
                ]
            },
            C.INVALID_ARGUMENT,
            "filesystem ext4 not supported, only xfs",
        ),
        (
            {
                "volume_capabilities": [
                    pb.VolumeCapability(
                        mount={}, access_mode={"mode": Mode.MULTI_NODE_MULTI_WRITER}
                    )
                ]
            },
            C.INVALID_ARGUMENT,
            "access mode MULTI_NODE_MULTI_WRITER not supported",
        ),
        (
            {"volume_capabilities": [pb.VolumeCapability(access_mode=FS.access_mode)]},
            C.INVALID_ARGUMENT,
            "access type missing",
        ),
        (
            {"volume_capabilities": [FS, BLOCK]},
            C.INVALID_ARGUMENT,
            "volume capabilities need exactly one access type",
        ),
        (source(snapshot={"snapshot_id": "x"}), C.NOT_FOUND, "snapshot x not found"),
        (
            source(snapshot={"snapshot_id": "../x"}),
            C.NOT_FOUND,
            "snapshot ../x not found",
        ),
        (source(volume={"volume_id": "x"}), C.NOT_FOUND, "volume x not found"),
        (
            source(volume={"volume_id": "../x"}),
            C.NOT_FOUND,
            "source volume ../x not found",
        ),
    ],
)
def test_create_refuses(
    ctl: csi.Controller,
    fields: dict[str, object],
    code: grpc.StatusCode,
    message: str,
) -> None:
    request = {"name": "pvc-1", **fields}
    assert refusal(ctl, "CreateVolume", **request) == (code, message)


def test_snapshot_restore_clone(
    ctl: csi.Controller, k: FakeKernel, drv: Driver
) -> None:
    create(ctl, "pvc-1", 400 * MIB)
    drv.attach("pvc-1")
    k.log.clear()
    snap = call(ctl, "CreateSnapshot", name="snap-1", source_volume_id="pvc-1").snapshot
    assert (
        snap.snapshot_id,
        snap.source_volume_id,
        snap.size_bytes,
        snap.ready_to_use,
    ) == (
        "snap-1",
        "pvc-1",
        400 * MIB,
        True,
    )
    assert [e[0] for e in k.log] == ["dm_suspend", "flush", "dm_resume"]  # taken frozen
    again = call(
        ctl, "CreateSnapshot", name="snap-1", source_volume_id="pvc-1"
    ).snapshot
    assert again.creation_time == snap.creation_time
    # A fixed mtime whose seconds do not end in 0, so a wrong nanosecond split fails every run.
    stamp = 1_700_000_001_234_567_891
    os.utime(k.store.snapshot("snap-1"), ns=(stamp, stamp))
    again = call(
        ctl, "CreateSnapshot", name="snap-1", source_volume_id="pvc-1"
    ).snapshot
    assert again.creation_time.ToNanoseconds() == stamp
    assert refusal(ctl, "CreateSnapshot", name="snap-1", source_volume_id="pvc-2") == (
        C.ALREADY_EXISTS,
        "snapshot snap-1 exists for another volume",
    )
    assert refusal(ctl, "CreateSnapshot", name="snap-2", source_volume_id="pvc-2") == (
        C.NOT_FOUND,
        "volume pvc-2 not found",
    )
    restored = create(
        ctl,
        "pvc-2",
        300 * MIB,
        volume_content_source={"snapshot": {"snapshot_id": "snap-1"}},
    )
    assert restored.capacity_bytes == 400 * MIB
    assert restored.content_source.snapshot.snapshot_id == "snap-1"
    k.log.clear()
    clone = create(
        ctl,
        "pvc-3",
        800 * MIB,
        volume_content_source={"volume": {"volume_id": "pvc-1"}},
    )
    assert clone.capacity_bytes == 800 * MIB
    assert [e[0] for e in k.log] == ["dm_suspend", "flush", "dm_resume"]
    assert refusal(
        ctl,
        "CreateVolume",
        name="pvc-4",
        volume_capabilities=[FS],
        capacity_range={"limit_bytes": 300 * MIB},
        volume_content_source={"volume": {"volume_id": "pvc-1"}},
    ) == (
        C.OUT_OF_RANGE,
        f"source is {400 * MIB} bytes, above the limit {300 * MIB}",
    )
    call(ctl, "DeleteSnapshot", snapshot_id="snap-1")
    call(ctl, "DeleteSnapshot", snapshot_id="snap-1")
    call(ctl, "DeleteSnapshot", snapshot_id="../x")
    assert not k.store.snapshot("snap-1").exists()
    retried = create(
        ctl,
        "pvc-2",
        300 * MIB,
        volume_content_source={"snapshot": {"snapshot_id": "snap-1"}},
    )
    assert (
        retried.capacity_bytes == 400 * MIB
    )  # a retry finds the volume, not the gone source
    assert k.store.volume(
        "pvc-2"
    ).exists()  # restores and clones do not depend on their source


def test_delete_refuses_staged_volume(
    ctl: csi.Controller, drv: Driver, k: FakeKernel
) -> None:
    create(ctl, "pvc-1")
    drv.attach("pvc-1")
    assert refusal(ctl, "DeleteVolume", volume_id="pvc-1") == (
        C.FAILED_PRECONDITION,
        "volume pvc-1 is staged",
    )
    drv.detach("pvc-1")
    call(ctl, "DeleteVolume", volume_id="pvc-1")
    call(ctl, "DeleteVolume", volume_id="pvc-1")
    call(ctl, "DeleteVolume", volume_id="../x")
    assert not k.store.volume("pvc-1").exists()
    assert refusal(ctl, "DeleteVolume") == (C.INVALID_ARGUMENT, "volume ID missing")


def test_validate_capabilities(ctl: csi.Controller) -> None:
    create(ctl, "pvc-1")
    ok = call(
        ctl, "ValidateVolumeCapabilities", volume_id="pvc-1", volume_capabilities=[FS]
    )
    assert ok.confirmed.volume_capabilities == [FS]
    multi = pb.VolumeCapability(
        mount={}, access_mode={"mode": Mode.MULTI_NODE_READER_ONLY}
    )
    no = call(
        ctl,
        "ValidateVolumeCapabilities",
        volume_id="pvc-1",
        volume_capabilities=[multi],
    )
    assert not no.HasField("confirmed")
    assert no.message == "access mode MULTI_NODE_READER_ONLY not supported"
    assert refusal(
        ctl, "ValidateVolumeCapabilities", volume_id="x", volume_capabilities=[FS]
    ) == (C.NOT_FOUND, "volume x not found")


def test_controller_capabilities(ctl: csi.Controller) -> None:
    caps = {c.rpc.type for c in call(ctl, "ControllerGetCapabilities").capabilities}
    assert pb.ControllerServiceCapability.RPC.CLONE_VOLUME in caps
    assert pb.ControllerServiceCapability.RPC.LIST_VOLUMES not in caps


def test_expand(ctl: csi.Controller, drv: Driver, k: FakeKernel) -> None:
    create(ctl, "pvc-1", 400 * MIB)
    grow = call(
        ctl,
        "ControllerExpandVolume",
        volume_id="pvc-1",
        capacity_range={"required_bytes": 500 * MIB},
    )
    assert (grow.capacity_bytes, grow.node_expansion_required) == (500 * MIB, True)
    same = call(
        ctl,
        "ControllerExpandVolume",
        volume_id="pvc-1",
        capacity_range={"required_bytes": 500 * MIB},
        volume_capability=BLOCK,
    )
    assert not same.node_expansion_required
    assert refusal(
        ctl,
        "ControllerExpandVolume",
        volume_id="pvc-1",
        capacity_range={"required_bytes": 400 * MIB},
    ) == (
        C.OUT_OF_RANGE,
        f"volume pvc-1 is {500 * MIB} bytes; shrinking is refused",
    )
    assert refusal(
        ctl,
        "ControllerExpandVolume",
        volume_id="pvc-9",
        capacity_range={"required_bytes": 400 * MIB},
    ) == (C.NOT_FOUND, "volume pvc-9 not found")
    drv.attach("pvc-1")
    call(
        ctl,
        "ControllerExpandVolume",
        volume_id="pvc-1",
        capacity_range={"required_bytes": 600 * MIB},
    )
    assert k.devs["pvc-1"].size == 600 * MIB
    k.store.volume("pvc-1").write_bytes(
        header(700 * MIB)
    )  # an earlier try grew only the image
    call(
        ctl,
        "ControllerExpandVolume",
        volume_id="pvc-1",
        capacity_range={"required_bytes": 700 * MIB},
    )
    assert k.devs["pvc-1"].size == 700 * MIB


def test_unexpected_error_is_internal(ctl: csi.Controller, k: FakeKernel) -> None:
    create(ctl, "pvc-1")
    path = k.store.volume("pvc-1")
    path.write_bytes(b"not qcow2")
    assert refusal(
        ctl,
        "ControllerExpandVolume",
        volume_id="pvc-1",
        capacity_range={"required_bytes": 400 * MIB},
    ) == (C.INTERNAL, f"ValueError: {path} is not a qcow2 image")


STAGE = "/kubelet/plugins/x/globalmount"


def stage(node: csi.Node, vid: str, cap: pb.VolumeCapability = FS) -> object:
    return call(
        node,
        "NodeStageVolume",
        volume_id=vid,
        staging_target_path=STAGE + vid,
        volume_capability=cap,
    )


def publish(
    node: csi.Node,
    vid: str,
    target: Path,
    cap: pb.VolumeCapability = FS,
    *,
    readonly: bool = False,
) -> object:
    return call(
        node,
        "NodePublishVolume",
        volume_id=vid,
        staging_target_path=STAGE + vid,
        target_path=str(target),
        volume_capability=cap,
        readonly=readonly,
    )


def test_filesystem_lifecycle(
    runs: list[tuple[str, ...]],
    node: csi.Node,
    ctl: csi.Controller,
    k: FakeKernel,
    tmp_path: Path,
) -> None:
    create(ctl, "pvc-1")
    stage(node, "pvc-1")
    stage(node, "pvc-1")
    dev = k.devs["pvc-1"].path
    assert k.mounted == {STAGE + "pvc-1": dev}
    assert runs == [("xfs_growfs", STAGE + "pvc-1")]
    target = tmp_path / "pod" / "mount"
    publish(node, "pvc-1", target, readonly=True)
    publish(node, "pvc-1", target, readonly=True)
    assert ("bind", STAGE + "pvc-1", str(target), True) in k.log
    second = tmp_path / "pod2" / "mount"
    publish(node, "pvc-1", second)  # ReadWriteOnce: two pods on the node
    call(node, "NodeUnpublishVolume", volume_id="pvc-1", target_path=str(second))
    call(node, "NodeExpandVolume", volume_id="pvc-1", volume_path=str(target))
    assert runs[-1] == ("xfs_growfs", str(target))
    call(node, "NodeUnpublishVolume", volume_id="pvc-1", target_path=str(target))
    call(node, "NodeUnpublishVolume", volume_id="pvc-1", target_path=str(target))
    assert not target.exists()
    call(
        node,
        "NodeUnstageVolume",
        volume_id="pvc-1",
        staging_target_path=STAGE + "pvc-1",
    )
    call(
        node,
        "NodeUnstageVolume",
        volume_id="pvc-1",
        staging_target_path=STAGE + "pvc-1",
    )
    assert (k.mounted, k.devs) == ({}, {})


def test_block_lifecycle(
    runs: list[tuple[str, ...]],
    node: csi.Node,
    ctl: csi.Controller,
    k: FakeKernel,
    tmp_path: Path,
) -> None:
    create(ctl, "blk-1", MIB, BLOCK)
    stage(node, "blk-1", BLOCK)
    assert k.mounted == {}
    target = tmp_path / "pod" / "dev"
    publish(node, "blk-1", target, BLOCK)
    assert target.is_file()
    assert k.mounted == {str(target): k.devs["blk-1"].path}
    # ReadWriteOncePod: one pod only.
    assert refusal(
        node,
        "NodePublishVolume",
        volume_id="blk-1",
        staging_target_path=STAGE + "blk-1",
        target_path=str(tmp_path / "pod2" / "dev"),
        volume_capability=BLOCK,
    ) == (C.FAILED_PRECONDITION, f"volume blk-1 is published at {target}")
    exp = call(
        node,
        "NodeExpandVolume",
        volume_id="blk-1",
        volume_path=str(target),
        volume_capability=BLOCK,
    )
    assert exp.capacity_bytes == MIB
    assert runs == []
    call(node, "NodeUnpublishVolume", volume_id="blk-1", target_path=str(target))
    assert not target.exists()


def test_publish_needs_stage(
    node: csi.Node, ctl: csi.Controller, tmp_path: Path
) -> None:
    create(ctl, "pvc-1")
    not_staged = (C.FAILED_PRECONDITION, "volume pvc-1 is not staged")
    assert (
        refusal(
            node,
            "NodePublishVolume",
            volume_id="pvc-1",
            staging_target_path=STAGE,
            target_path=str(tmp_path / "t"),
            volume_capability=FS,
        )
        == not_staged
    )
    assert (
        refusal(node, "NodeExpandVolume", volume_id="pvc-1", volume_path="/x")
        == not_staged
    )
    stage(node, "pvc-1")
    assert refusal(
        node, "NodeExpandVolume", volume_id="pvc-1", volume_path="/nope"
    ) == (C.NOT_FOUND, "volume path /nope not found")
    assert refusal(
        node,
        "NodeStageVolume",
        volume_id="pvc-9",
        staging_target_path=STAGE,
        volume_capability=FS,
    ) == (C.NOT_FOUND, "volume pvc-9 not found")


def test_failed_stage_undoes_itself(
    node: csi.Node, ctl: csi.Controller, k: FakeKernel, monkeypatch: pytest.MonkeyPatch
) -> None:
    create(ctl, "pvc-1")

    def growfs_fails(*args: str) -> None:
        raise subprocess.CalledProcessError(1, args)

    monkeypatch.setattr(csi, "run", growfs_fails)
    request = {
        "volume_id": "pvc-1",
        "staging_target_path": STAGE,
        "volume_capability": FS,
    }
    assert refusal(node, "NodeStageVolume", **request) == (
        C.INTERNAL,
        f"CalledProcessError: Command ('xfs_growfs', '{STAGE}') returned non-zero exit status 1.",
    )
    k.fail.add("mount")
    assert refusal(node, "NodeStageVolume", **request) == (
        C.INTERNAL,
        "OSError: [Errno 16] mount failed",
    )
    assert (k.mounted, k.devs, k.nbd) == ({}, {}, {})


def test_unstage_of_busy_device_is_failed_precondition(
    node: csi.Node, ctl: csi.Controller, k: FakeKernel
) -> None:
    create(ctl, "pvc-1")
    stage(node, "pvc-1")
    k.fail.add("dm_remove")
    assert refusal(
        node,
        "NodeUnstageVolume",
        volume_id="pvc-1",
        staging_target_path=STAGE + "pvc-1",
    ) == (
        C.FAILED_PRECONDITION,
        "volume pvc-1 is still in use: [Errno 16] dm_remove failed",
    )
    assert refusal(node, "NodeUnstageVolume") == (
        C.INVALID_ARGUMENT,
        "volume ID missing",
    )


def test_format_if_blank(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runs: list[tuple[str, ...]] = []
    monkeypatch.setattr(csi, "run", lambda *args: runs.append(args))
    blank, xfs, other = tmp_path / "blank", tmp_path / "xfs", tmp_path / "other"
    blank.write_bytes(b"\0" * MIB + b"past what it reads")
    xfs.write_bytes(b"XFSB" + b"\0" * MIB)
    other.write_bytes(b"\0" * 4096 + b"\x53\xef" + b"\0" * MIB)
    csi.format_if_blank(str(blank))
    csi.format_if_blank(str(xfs))
    with pytest.raises(csi.CsiError, match="holds data that is not XFS") as e:
        csi.format_if_blank(str(other))
    assert e.value.code == C.FAILED_PRECONDITION
    assert runs == [("mkfs.xfs", "-q", str(blank))]


def test_run_raises_on_failure_and_logs_only_errors(
    capfd: pytest.CaptureFixture[str],
) -> None:
    csi.run("echo", "geometry")
    with pytest.raises(subprocess.CalledProcessError):
        csi.run("ls", "/missing")
    out, err = capfd.readouterr()
    assert out == ""
    assert "/missing" in err


def test_volume_stats(
    node: csi.Node,
    ctl: csi.Controller,
    k: FakeKernel,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    usage = pb.VolumeUsage
    create(ctl, "pvc-1")
    stage(node, "pvc-1")
    target = tmp_path / "pod" / "mount"
    publish(node, "pvc-1", target)
    # bsize, frsize, blocks, bfree, bavail, files, ffree, favail, flag, namemax
    fs = os.statvfs_result((65536, 4096, 1000, 400, 300, 90, 70, 60, 0, 255))
    monkeypatch.setattr(csi.os, "statvfs", {str(target): fs}.__getitem__)
    stats = call(node, "NodeGetVolumeStats", volume_id="pvc-1", volume_path=str(target))
    assert list(stats.usage) == [
        usage(unit=usage.BYTES, total=4096000, used=600 * 4096, available=300 * 4096),
        usage(unit=usage.INODES, total=90, used=20, available=60),
    ]
    create(ctl, "blk-1", MIB, BLOCK)
    stage(node, "blk-1", BLOCK)
    dev = tmp_path / "pod" / "dev"
    publish(node, "blk-1", dev, BLOCK)
    stats = call(node, "NodeGetVolumeStats", volume_id="blk-1", volume_path=str(dev))
    assert list(stats.usage) == [usage(unit=usage.BYTES, total=MIB)]
    # A path where another volume is mounted.
    assert refusal(
        node, "NodeGetVolumeStats", volume_id="pvc-1", volume_path=str(dev)
    ) == (C.NOT_FOUND, f"volume pvc-1 is not mounted at {dev}")
    assert k.mounted[str(dev)] == k.devs["blk-1"].path


def test_volume_stats_refusals(node: csi.Node, ctl: csi.Controller) -> None:
    def stats(**fields: str) -> tuple[grpc.StatusCode, str]:
        return refusal(node, "NodeGetVolumeStats", **fields)

    assert stats(volume_path="/x") == (C.INVALID_ARGUMENT, "volume ID missing")
    assert stats(volume_id="pvc-1") == (C.INVALID_ARGUMENT, "volume path missing")
    assert stats(volume_id="pvc-1", volume_path="/x") == (
        C.NOT_FOUND,
        "volume pvc-1 not found",
    )
    assert stats(volume_id="a/b", volume_path="/x") == (
        C.NOT_FOUND,
        "volume a/b not found",
    )
    create(ctl, "pvc-1")
    assert stats(volume_id="pvc-1", volume_path="/x") == (
        C.NOT_FOUND,
        "volume pvc-1 is not mounted at /x",
    )


def test_polled_calls_log_only_failures(
    node: csi.Node, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO):
        call(node, "NodeGetCapabilities")
        refusal(node, "NodeGetVolumeStats", volume_id="pvc-1", volume_path="/x")
        refusal(node, "NodeExpandVolume", volume_id="pvc-1", volume_path="/x")
    assert caplog.messages == [
        "NodeGetVolumeStats: NOT_FOUND volume pvc-1 not found",
        'NodeExpandVolume volume_id: "pvc-1" volume_path: "/x"',
        "NodeExpandVolume: NOT_FOUND volume pvc-1 not found",
    ]


def test_node_info_and_capabilities(node: csi.Node) -> None:
    info = call(node, "NodeGetInfo")
    assert info.node_id == "node-1"
    assert info.accessible_topology.segments == csi.TOPOLOGY
    caps = {c.rpc.type for c in call(node, "NodeGetCapabilities").capabilities}
    assert pb.NodeServiceCapability.RPC.STAGE_UNSTAGE_VOLUME in caps
    assert pb.NodeServiceCapability.RPC.GET_VOLUME_STATS in caps
