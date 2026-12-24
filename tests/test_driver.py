# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Hannu Teulahti
import logging
from concurrent.futures import ThreadPoolExecutor
lazy from pathlib import Path

import pytest
from conftest import Dev, FakeKernel, header

from qcow2_csi.driver import Driver, InUseError

MIB = 1 << 20


def volume(k: FakeKernel, vid: str, size: int = 300 * MIB) -> None:
    k.store.volume(vid).write_bytes(header(size))


def ops(k: FakeKernel) -> list[object]:
    return [entry[0] for entry in k.log]


def test_attach_detach(k: FakeKernel, drv: Driver) -> None:
    volume(k, "pvc-1")
    dev = drv.attach("pvc-1")
    assert k.log == [
        ("export", "pvc-1", str(k.store.volume("pvc-1"))),
        ("handshake", "pvc-1"),
        ("connect", "pvc-1", 300 * MIB, 0x0D6D),
        ("dm_create", "pvc-1", 0, 300 * MIB),
    ]
    assert k.staged() == {"pvc-1": (dev, 0)}
    assert k.devs["pvc-1"].size == 300 * MIB
    drv.detach("pvc-1")
    drv.detach("pvc-1")  # repeated unstage
    assert (k.devs, k.nbd, drv.qsd.exports, drv.socks) == ({}, {}, set(), {})  # ty: ignore[missing-attribute]


@pytest.mark.parametrize("failing", ["connect", "dm_create"])
def test_failed_attach_undoes_itself(k: FakeKernel, drv: Driver, failing: str) -> None:
    volume(k, "pvc-1")
    k.fail.add(failing)
    with pytest.raises(OSError, match=failing):
        drv.attach("pvc-1")
    assert (k.devs, k.nbd, drv.qsd.exports, drv.socks) == ({}, {}, set(), {})  # ty: ignore[missing-attribute]


def test_detach_of_open_device_is_in_use(k: FakeKernel, drv: Driver) -> None:
    volume(k, "pvc-1")
    drv.attach("pvc-1")
    k.fail.add("dm_remove")
    with pytest.raises(InUseError, match="still in use"):
        drv.detach("pvc-1")
    assert "pvc-1" in k.devs
    assert k.nbd == {0: "pvc-1"}


def test_quiesced_drains_and_flushes_staged_volume(k: FakeKernel, drv: Driver) -> None:
    volume(k, "pvc-1")
    volume(k, "pvc-2")
    drv.attach("pvc-1")
    k.log.clear()
    with drv.quiesced("pvc-1"):
        assert k.devs["pvc-1"].suspended
    with drv.quiesced("pvc-2"):
        pass
    k.fail.add("flush")
    with pytest.raises(OSError, match="flush"), drv.quiesced("pvc-1"):
        pass
    assert ops(k) == [
        "dm_suspend",
        "flush",
        "dm_resume",
        "dm_suspend",
        "flush",
        "dm_resume",
    ]
    assert not k.devs["pvc-1"].suspended


def test_grow_unstaged_resizes_file(k: FakeKernel, drv: Driver) -> None:
    volume(k, "pvc-1")
    volume(k, "lost")
    k.devs["lost"] = Dev("/dev/dm-0", None, 300 * MIB)  # ty: ignore[invalid-argument-type]  # recover could not take it
    drv.grow("pvc-1", 600 * MIB)
    drv.grow("lost", 600 * MIB)
    assert k.store.volume("pvc-1").read_bytes() == header(600 * MIB)
    assert k.store.volume("lost").read_bytes() == header(600 * MIB)
    assert "dm_suspend" not in ops(k)


def test_grow_staged_reconnects_with_new_size(k: FakeKernel, drv: Driver) -> None:
    volume(k, "pvc-1")
    drv.attach("pvc-1")
    k.log.clear()
    drv.grow("pvc-1", 600 * MIB)
    assert k.log == [
        ("dm_suspend", "pvc-1"),
        ("qsd_resize", "pvc-1", 600 * MIB),
        ("handshake", "pvc-1"),
        ("reconfigure", 0, "pvc-1", 600 * MIB),
        ("dm_resize", "pvc-1", 0, 600 * MIB),
    ]
    assert k.peers[0].recv(1) == b""  # the old connection was shut down


def test_failed_grow_restores_the_connection(k: FakeKernel, drv: Driver) -> None:
    volume(k, "pvc-1")
    drv.attach("pvc-1")
    k.log.clear()
    k.fail.add("qsd_resize")
    with pytest.raises(OSError, match="qsd_resize"):
        drv.grow("pvc-1", 600 * MIB)
    assert k.log[-3:] == [
        ("handshake", "pvc-1"),
        ("reconfigure", 0, "pvc-1", None),
        ("dm_resume", "pvc-1"),
    ]
    assert "pvc-1" in drv.socks


def test_failed_reconfigure_reconnects(
    k: FakeKernel, drv: Driver, monkeypatch: pytest.MonkeyPatch
) -> None:
    volume(k, "pvc-1")
    drv.attach("pvc-1")
    reconfigure = drv.nbd.reconfigure

    def no_new_size(
        index: int, vid: str, sock: object, size: int | None = None
    ) -> None:
        if size is not None:
            raise OSError(22, "reconfigure failed")
        reconfigure(index, vid, sock, size)  # ty: ignore[invalid-argument-type]

    monkeypatch.setattr(drv.nbd, "reconfigure", no_new_size)
    k.log.clear()
    with pytest.raises(OSError, match="reconfigure"):
        drv.grow("pvc-1", 600 * MIB)
    assert k.log[-2:] == [("reconfigure", 0, "pvc-1", None), ("dm_resume", "pvc-1")]
    assert drv.socks == {"pvc-1": k.socks[-1]}
    assert [s.fileno() == -1 for s in k.socks] == [True, True, False]


def test_failed_reconnect_still_resumes(k: FakeKernel, drv: Driver) -> None:
    volume(k, "pvc-1")
    drv.attach("pvc-1")
    k.fail |= {"qsd_resize", "handshake"}
    with pytest.raises(OSError, match="handshake"):
        drv.grow("pvc-1", 600 * MIB)
    assert not k.devs["pvc-1"].suspended


def test_failed_device_resize_keeps_new_connection(k: FakeKernel, drv: Driver) -> None:
    volume(k, "pvc-1")
    drv.attach("pvc-1")
    k.fail.add("dm_resize")
    with pytest.raises(OSError, match="dm_resize"):
        drv.grow("pvc-1", 600 * MIB)
    assert ops(k).count("handshake") == len(["attach", "reconnect with the new size"])
    assert not k.devs["pvc-1"].suspended


def test_recover_takes_over_staged_volumes(
    k: FakeKernel, drv: Driver, caplog: pytest.LogCaptureFixture
) -> None:
    volume(k, "pvc-1")
    k.devs = {"gone": Dev("/dev/dm-1", 1, MIB)}
    k.devs["lost"] = Dev("/dev/dm-2", None, MIB)  # ty: ignore[invalid-argument-type]
    k.devs["pvc-1"] = Dev(
        "/dev/dm-0", 0, 300 * MIB, suspended=True
    )  # after the ones it skips
    k.nbd = {0: "pvc-1", 1: "gone", 3: "orphan"}
    with caplog.at_level(logging.INFO):
        drv.recover()
    assert k.log == [
        ("export", "pvc-1", str(k.store.volume("pvc-1"))),
        ("handshake", "pvc-1"),
        ("reconfigure", 0, "pvc-1", None),
        ("dm_resume", "pvc-1"),
        ("disconnect", 3),
    ]
    assert caplog.messages == [
        "staged volume gone has no nbd device or image; leaving it",
        "staged volume lost has no nbd device or image; leaving it",
        "took over volume pvc-1 (/dev/dm-0 on nbd0)",
        "disconnecting nbd3 of unstaged volume orphan",
    ]


def test_recover_does_not_resume_running_device(k: FakeKernel, drv: Driver) -> None:
    volume(k, "pvc-1")
    k.devs = {"pvc-1": Dev("/dev/dm-0", 0, 300 * MIB)}
    k.nbd = {0: "pvc-1"}
    drv.recover()
    assert "dm_resume" not in ops(k)


def test_handover_leaves_no_request_in_flight(k: FakeKernel, drv: Driver) -> None:
    volume(k, "pvc-1")
    drv.attach("pvc-1")
    k.devs["left"] = Dev("/dev/dm-9", None, MIB)  # ty: ignore[invalid-argument-type]  # recover could not take it
    k.log.clear()
    drv.handover()
    assert ops(k) == ["dm_suspend", "dm_resume", "dm_suspend", "dm_resume", "quit"]
    assert k.peers[0].recv(1) == b""
    assert k.devs["pvc-1"].index == 0  # device stays for the next driver


def test_driver_keeps_the_socket_it_hands_the_kernel(
    k: FakeKernel, drv: Driver
) -> None:
    volume(k, "pvc-1")
    drv.attach("pvc-1")
    assert drv.socks == {"pvc-1": k.socks[0]}
    drv.handover()
    assert k.socks[0].fileno() == -1


def test_a_drain_waits_for_the_change_in_progress(drv: Driver) -> None:
    """A volume being staged is not among the staged ones yet, so a drain that looked now would end too early."""
    with drv.lock, ThreadPoolExecutor() as pool:
        assert not pool.submit(drv.activity.acquire, blocking=False).result()


def test_trim_staged_filesystems(
    k: FakeKernel, drv: Driver, caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    for vid in ("blk-1", "pvc-1", "pvc-2"):  # the skipped one first
        volume(k, vid)
        drv.attach(vid)
    stage1, stage2, block = tmp_path / "1", tmp_path / "2", tmp_path / "blk"
    stage1.mkdir()
    stage2.mkdir()
    block.touch()
    k.mounted = {
        str(stage1): k.devs["pvc-1"].path,
        str(stage2): k.devs["pvc-2"].path,
        str(block): k.devs["blk-1"].path,
    }
    k.log.clear()
    with caplog.at_level(logging.INFO):
        drv.trim()
        k.fail.add("fitrim")
        drv.trim()
    assert [e for e in k.log if e[0] == "fitrim"] == [
        ("fitrim", str(stage1)),
        ("fitrim", str(stage2)),
    ] * 2
    assert caplog.messages == [
        "trimmed pvc-1",
        "trimmed pvc-2",
        "trim pvc-1: [Errno 16] fitrim failed",
        "trim pvc-2: [Errno 16] fitrim failed",
    ]
