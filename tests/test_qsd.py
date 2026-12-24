# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Hannu Teulahti
import queue
import re
import signal
import struct
import threading
lazy from collections.abc import Iterator
lazy from pathlib import Path

import pytest

from qcow2_csi import kernel, store
from qcow2_csi.qsd import QmpError, Qsd, node_name

READ_ONLY = 1 << 1  # NBD transmission flag
VID = "pvc-" + "f" * 124  # the longest volume ID


@pytest.fixture
def daemon(tmp_path: Path) -> Iterator[Qsd]:
    d = Qsd(tmp_path)
    yield d
    if d.proc.poll() is None:
        d.quit()


def image(tmp_path: Path) -> str:
    path = tmp_path / "v.qcow2"
    store.qemu_img("create", "-q", "-f", "qcow2", str(path), "1G")
    return str(path)


def nodes(d: Qsd) -> set[str]:
    return {n["node-name"] for n in d.cmd("query-named-block-nodes")}


def test_node_name_fits_qemu() -> None:
    assert re.fullmatch("v[0-9a-f]{30}", node_name(VID))


def test_add_exports_writable_volume(daemon: Qsd, tmp_path: Path) -> None:
    daemon.add(VID, image(tmp_path))
    sock, size, flags = kernel.nbd_handshake(str(tmp_path / "nbd.sock"), VID)
    sock.close()
    assert (size, flags & READ_ONLY) == (1 << 30, 0)


def test_sector_size_follows_xfs(daemon: Qsd, tmp_path: Path) -> None:
    raw = tmp_path / "xfs.raw"
    raw.write_bytes(b"XFSB".ljust(102, b"\0") + struct.pack(">H", 512) + bytes(1 << 20))
    xfs = str(tmp_path / "xfs.qcow2")
    store.qemu_img("convert", "-q", "-f", "raw", "-O", "qcow2", str(raw), xfs)
    sizes = []
    for vid, path in ((VID, image(tmp_path)), ("xfs", xfs)):
        daemon.add(vid, path)
        sock, _, _ = kernel.nbd_handshake(daemon.nbd_path, vid)
        with sock:
            sizes.append(kernel.sector_size(sock))
    assert sizes == [4096, 512]


def test_remove_drops_connected_export(daemon: Qsd, tmp_path: Path) -> None:
    daemon.add(VID, image(tmp_path))
    sock, _, _ = kernel.nbd_handshake(daemon.nbd_path, VID)
    daemon.remove(VID)
    daemon.remove(VID)  # already gone
    sock.close()
    assert node_name(VID) not in nodes(daemon)
    assert daemon.cmd("query-block-exports") == []


def test_remove_waits_for_export_deleted_event(daemon: Qsd, tmp_path: Path) -> None:
    """The event comes before block-export-del returns for an idle export, after it for a connected one."""
    for vid, connected in (("idle", False), (VID, True)):
        daemon.add(vid, image(tmp_path))
        sock = kernel.nbd_handshake(daemon.nbd_path, vid)[0] if connected else None
        daemon.remove(vid)
        if sock:
            sock.close()
        assert daemon.events == []  # no stale event to end the next wait early
    assert daemon.cmd("query-block-exports") == []


def test_resize_of_connected_volume(daemon: Qsd, tmp_path: Path) -> None:
    daemon.add(VID, image(tmp_path))
    sock, _, _ = kernel.nbd_handshake(daemon.nbd_path, VID)
    daemon.resize(VID, 2 << 30)
    sock.close()
    sock, size, _ = kernel.nbd_handshake(daemon.nbd_path, VID)
    sock.close()
    assert size == 2 << 30


def test_failed_export_removes_node(daemon: Qsd, tmp_path: Path) -> None:
    daemon.cmd("blockdev-add", driver="null-co", **{"node-name": "other"})
    daemon.cmd(
        "block-export-add", type="nbd", id=node_name(VID), **{"node-name": "other"}
    )
    with pytest.raises(QmpError, match="block-export-add"):
        daemon.add(VID, image(tmp_path))
    assert nodes(daemon) == {"other"}


def test_watch_reports_unexpected_exit(daemon: Qsd) -> None:
    codes: queue.SimpleQueue[int] = queue.SimpleQueue()
    before = threading.enumerate()
    daemon.watch(codes.put)
    # A driver that fails to start leaves the daemon running, which must not keep the driver from exiting.
    assert [t.daemon for t in threading.enumerate() if t not in before] == [True]
    daemon.proc.kill()
    assert codes.get(timeout=5) == -signal.SIGKILL


def test_quit_is_not_reported(daemon: Qsd) -> None:
    reported: list[int] = []
    daemon.watch(reported.append)
    daemon.quit()
    assert daemon.proc.returncode == 0
    assert reported == []


def test_daemon_dying_mid_command_raises(daemon: Qsd) -> None:
    daemon.proc.kill()
    daemon.proc.wait()
    with pytest.raises(QmpError, match=r"^qemu-storage-daemon closed QMP$"):
        daemon._read()


def test_daemon_dying_with_unread_input_raises(daemon: Qsd) -> None:
    daemon.proc.send_signal(signal.SIGSTOP)
    daemon.file.write(b'{"execute": "query-version"}\n')
    daemon.file.flush()
    daemon.proc.kill()
    daemon.proc.wait()
    with pytest.raises(QmpError, match=r"^qemu-storage-daemon closed QMP$"):
        daemon._read()
