# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Hannu Teulahti

"""The driver's own kernel calls (qcow2_csi/kernel.py), checked against prepared replies."""

import ctypes
import errno
import os
import socket
import struct
import threading
lazy from collections.abc import Generator
lazy from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from qcow2_csi import kernel

SIZE, FLAGS = 300 << 20, 0x0D6D


def reply(rtype: int, payload: bytes = b"", magic: int = kernel.REP_MAGIC) -> bytes:
    return struct.pack(">QIII", magic, kernel.NBD_OPT_GO, rtype, len(payload)) + payload


INFO = reply(
    kernel.NBD_REP_INFO, struct.pack(">HQH", kernel.NBD_INFO_EXPORT, SIZE, FLAGS)
)
OTHER_INFO = reply(
    kernel.NBD_REP_INFO, struct.pack(">HH", 3, 0)
)  # NBD_INFO_BLOCK_SIZE, not needed
GREETING = b"NBDMAGIC" + kernel.OPT_MAGIC + struct.pack(">H", 3)


def serve(tmp_path: Path, greeting: bytes, *replies: bytes) -> tuple[str, list[bytes]]:
    """Answer one NBD client with fixed bytes; return the socket path and what the client sent."""
    path = str(tmp_path / "nbd.sock")
    listener = socket.socket(socket.AF_UNIX)
    listener.bind(path)
    listener.listen()
    received: list[bytes] = []

    def run() -> None:
        conn, _ = listener.accept()
        with conn, conn.makefile("rb") as f:
            conn.sendall(greeting)
            received.append(f.read(4))
            header = f.read(16)
            if len(header) == 16:  # noqa: PLR2004 - the client sent its option
                received.append(header + f.read(struct.unpack(">I", header[12:])[0]))
                conn.sendall(b"".join(replies))

    threading.Thread(target=run, daemon=True).start()
    return path, received


def test_handshake_selects_export(tmp_path: Path) -> None:
    path, received = serve(
        tmp_path, GREETING, OTHER_INFO, INFO, reply(kernel.NBD_REP_ACK)
    )
    sock, size, flags = kernel.nbd_handshake(path, "pvc-1")
    sock.close()
    assert (size, flags) == (SIZE, FLAGS)
    assert received[0] == struct.pack(">I", 3)
    assert (
        received[1]
        == kernel.OPT_MAGIC + struct.pack(">IIi", 7, 11, 5) + b"pvc-1" + b"\0\0"
    )


@pytest.mark.parametrize(
    ("greeting", "replies", "error"),
    [
        (b"NBDMAGIC" + b"oldstyle" + b"\0\0", [], "not a fixed-newstyle"),
        (
            GREETING,
            [reply(kernel.NBD_REP_FLAG_ERROR | 6, b"unknown export")],
            "unknown export",
        ),
        (GREETING, [reply(kernel.NBD_REP_ACK, magic=1)], "bad NBD reply magic"),
        (GREETING, [reply(kernel.NBD_REP_ACK)], "no export information"),
        (GREETING, [INFO], "closed the connection"),
    ],
)
def test_handshake_refuses(
    tmp_path: Path, greeting: bytes, replies: list[bytes], error: str
) -> None:
    path, _ = serve(tmp_path, greeting, *replies)
    with pytest.raises(ConnectionError, match=error):
        kernel.nbd_handshake(path, "pvc-1")


class Trickle:
    """A socket whose recv returns at most 4 bytes."""

    def __init__(self, data: bytes) -> None:
        self.data = data

    def recv(self, n: int) -> bytes:
        chunk, self.data = self.data[: min(n, 4)], self.data[min(n, 4) :]
        return chunk


def test_recv_joins_short_reads() -> None:
    assert kernel._recv(Trickle(b"abcdefXYZ"), 6) == b"abcdef"  # ty: ignore[invalid-argument-type]


@given(st.dictionaries(st.integers(1, 0x3FFF), st.binary(max_size=40)))
def test_netlink_attributes_round_trip(attrs: dict[int, bytes]) -> None:
    assert (
        kernel.nla_parse(b"".join(kernel.nla(t, v) for t, v in attrs.items())) == attrs
    )


class FakeNetlink:
    """Replays kernel replies: (type, sequence offset, payload) per message."""

    def __init__(self, *batches: list[tuple[int, int, bytes]]) -> None:
        self.batches = list(batches)
        self.sent: list[bytes] = []

    def send(self, data: bytes) -> None:
        self.sent.append(data)

    def recv(self, _size: int) -> bytes:
        seq = struct.unpack_from("=I", self.sent[-1], 8)[0]
        return b"".join(
            struct.pack("=IHHII", 16 + len(p), t, 0, seq + off, 0)
            + p
            + b"\0" * (-len(p) % 4)
            for t, off, p in self.batches.pop(0)
        )


def ack(err: int = 0) -> tuple[int, int, bytes]:
    return (kernel.NLMSG_ERROR, 0, struct.pack("=i", err) + b"\0" * 16)


def genl_reply(*attrs: bytes) -> tuple[int, int, bytes]:
    return (30, 0, b"\1\1\0\0" + b"".join(attrs))


def nbd_with(*batches: list[tuple[int, int, bytes]]) -> tuple[kernel.Nbd, FakeNetlink]:
    family = genl_reply(kernel.nla(kernel.CTRL_ATTR_FAMILY_ID, struct.pack("=H", 33)))
    sock = FakeNetlink([family, ack()], *batches)
    return kernel.Nbd(kernel.Genl("nbd", sock)), sock  # ty: ignore[invalid-argument-type]


@pytest.fixture
def events(
    monkeypatch: pytest.MonkeyPatch,
) -> Generator[tuple[socket.socket, list[int]]]:
    """Hand each Events a datagram socket; yield its peer, which sends the events, and what it joined."""
    mine, peer = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
    joined: list[int] = []
    real = kernel.Events

    def events(protocol: int, groups: int) -> kernel.Events:
        joined.extend((protocol, groups))
        return real(protocol, groups, mine)

    monkeypatch.setattr(kernel, "Events", events)
    with mine, peer:
        yield peer, joined


def test_events_join_a_real_group_and_time_out() -> None:
    with (
        kernel.Events(kernel.NETLINK_KOBJECT_UEVENT, kernel.UEVENT_KERNEL) as ev,
        pytest.raises(TimeoutError, match=r"disk: no event within 0\.05 seconds"),
    ):
        ev.wait(lambda _m: False, 0.05, "disk")


def test_events_return_at_the_match_and_stop_at_the_deadline() -> None:
    mine, peer = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
    with peer, kernel.Events(0, 0, mine) as ev:
        peer.send(b"other")
        peer.send(b"wanted")
        ev.wait(lambda m: m == b"wanted", 5, "x")
        peer.send(b"other")
        with pytest.raises(TimeoutError) as e:
            ev.wait(lambda m: m == b"wanted", 0, "x")
        assert e.value.errno == errno.ETIMEDOUT
    assert mine.fileno() == -1


def test_sector_size_read_error_raises() -> None:
    mine, peer = socket.socketpair()
    with mine, peer:
        peer.sendall(struct.pack(">IIQ", kernel.SIMPLE_REPLY_MAGIC, errno.EIO, 1))
        with pytest.raises(ConnectionError, match="error 5"):
            kernel.sector_size(mine)


def test_nbd_connect_returns_index_and_skips_stale_messages() -> None:
    nbd, sock = nbd_with(
        [(30, -1, b"stale"), genl_reply(kernel.nla_u32(kernel.A_INDEX, 7))], [ack()]
    )
    with socket.socket(socket.AF_UNIX) as s:
        index = 7
        assert nbd.connect(s, SIZE, FLAGS, "pvc-1", 512) == index
        family, cmd = struct.unpack_from("=H10xB", sock.sent[1], 4)
        attrs = kernel.nla_parse(sock.sent[1][20:])
        assert (family, cmd) == (33, kernel.NBD_CMD_CONNECT)
        assert attrs[kernel.A_SIZE] == struct.pack("=Q", SIZE)
        assert attrs[kernel.A_BLOCK_SIZE] == struct.pack("=Q", 512)
        assert attrs[kernel.A_BACKEND] == b"pvc-1\0"
        sock_fd = kernel.nla_parse(
            kernel.nla_parse(attrs[kernel.A_SOCKETS])[kernel.SOCK_ITEM]
        )
        assert sock_fd[kernel.SOCK_FD] == struct.pack("=I", s.fileno())


def test_nbd_reconfigure_and_disconnect() -> None:
    nbd, sock = nbd_with([ack()], [ack()], [ack()])
    with socket.socket(socket.AF_UNIX) as s:
        nbd.reconfigure(3, "pvc-1", s, SIZE)
        nbd.reconfigure(3, "pvc-1", s)
    nbd.disconnect(3)
    assert kernel.A_SIZE in kernel.nla_parse(sock.sent[1][20:])
    assert kernel.A_SIZE not in kernel.nla_parse(sock.sent[2][20:])
    assert struct.unpack_from("=B", sock.sent[3], 16)[0] == kernel.NBD_CMD_DISCONNECT


def test_netlink_error_raises() -> None:
    nbd, _ = nbd_with([ack(-errno.ENOSPC)])
    with pytest.raises(OSError, match="No space left") as e:
        nbd.disconnect(1)
    assert e.value.errno == errno.ENOSPC


@pytest.fixture
def sysfs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(kernel, "SYS_BLOCK", tmp_path)
    return tmp_path


def make_dev(sysfs: Path, name: str, files: dict[str, str]) -> None:
    for rel, text in files.items():
        (sysfs / name / rel).parent.mkdir(parents=True, exist_ok=True)
        (sysfs / name / rel).write_text(text)


def test_sysfs_discovery(sysfs: Path) -> None:
    make_dev(sysfs, "nbd0", {"backend": "pvc-1\n", "dev": "43:0\n"})
    make_dev(sysfs, "nbd1", {"dev": "43:16\n"})
    make_dev(
        sysfs,
        "dm-0",
        {
            "dm/name": kernel.dm_name("pvc-1") + "\n",
            "dm/uuid": "pvc-1\n",
            "dm/suspended": "1\n",
            "slaves/nbd0": "",
        },
    )
    make_dev(
        sysfs,
        "dm-1",
        {"dm/name": kernel.dm_name("pvc-2"), "dm/uuid": "pvc-2", "dm/suspended": "0"},
    )
    (sysfs / "dm-1" / "slaves").mkdir()
    make_dev(sysfs, "dm-2", {"dm/name": "other\n"})
    assert kernel.nbd_backends() == {"pvc-1": 0}
    assert kernel.staged() == {"pvc-1": ("/dev/dm-0", 0), "pvc-2": ("/dev/dm-1", None)}
    assert kernel.is_suspended("/dev/dm-0")
    assert not kernel.is_suspended("/dev/dm-1")


@pytest.fixture
def dm(
    tmp_path: Path, sysfs: Path, monkeypatch: pytest.MonkeyPatch
) -> list[tuple[int, bytes]]:
    """Record device-mapper ioctls; DM_DEV_CREATE reports device 253:5, DM_DEV_SUSPEND can be made to fail."""
    calls: list[tuple[int, bytes]] = []
    control = tmp_path / "control"
    control.touch()
    monkeypatch.setattr(kernel, "MAPPER_CONTROL", str(control))
    make_dev(sysfs, "nbd2", {"dev": "43:32\n"})

    def ioctl(_fd: int, request: int, buf: bytearray) -> None:
        nr = request & 0xFF
        calls.append((nr, bytes(buf)))
        if nr == kernel.DM_DEV_SUSPEND and calls[0][0] == -1:
            raise OSError(errno.EBUSY, "busy")
        if nr == kernel.DM_DEV_CREATE:
            struct.pack_into("=Q", buf, 40, (253 << 8) | 5)
        if nr == kernel.DM_DEV_REMOVE:  # nothing holds it open: removed at once
            flags = struct.unpack_from("=I", buf, DM_FLAGS_OFFSET)[0]
            struct.pack_into(
                "=I", buf, DM_FLAGS_OFFSET, flags & ~kernel.DM_DEFERRED_REMOVE
            )

    monkeypatch.setattr(kernel.fcntl, "ioctl", ioctl)
    return calls


DM_FLAGS_OFFSET = 28


def decode(buf: bytes) -> tuple[str, int, int, bytes, str]:
    fields = struct.unpack_from(kernel.DM_FMT, buf)
    return (
        fields[11].rstrip(b"\0").decode(),
        fields[7],
        fields[5],
        buf[kernel.DM_SIZE :],
        fields[12].rstrip(b"\0").decode(),
    )


def test_dm_create_loads_linear_table(dm: list[tuple[int, bytes]]) -> None:
    assert kernel.dm_create("pvc-1", 2, SIZE) == "/dev/dm-5"
    assert [nr for nr, _ in dm] == [
        kernel.DM_DEV_CREATE,
        kernel.DM_TABLE_LOAD,
        kernel.DM_DEV_SUSPEND,
    ]
    vid = "pvc-" + "a" * 124  # the longest CSI name
    assert kernel.dm_create(vid, 2, SIZE) == "/dev/dm-5"
    name, _, _, _, uuid = decode(dm[3][1])
    assert (len(name), uuid) == (42, vid)
    name, flags, targets, data, _ = decode(dm[1][1])
    assert (name, flags, targets) == (kernel.dm_name("pvc-1"), 0, 1)
    start, length, _, nxt, target = struct.unpack_from("=QQiI16s", data)
    assert (start, length, target.rstrip(b"\0")) == (0, SIZE // 512, b"linear")
    assert data[40:nxt].rstrip(b"\0") == b"43:32 0"
    assert decode(dm[2][1])[1] == 0  # resume


def test_dm_create_removes_device_when_activation_fails(
    dm: list[tuple[int, bytes]],
) -> None:
    dm.append((-1, b""))
    dm.reverse()
    with pytest.raises(OSError, match="busy"):
        kernel.dm_create("pvc-1", 2, SIZE)
    assert dm[-1][0] == kernel.DM_DEV_REMOVE


@pytest.mark.usefixtures("events")
def test_dm_suspend_resume_resize_remove(dm: list[tuple[int, bytes]]) -> None:
    kernel.dm_suspend("pvc-1")
    kernel.dm_resume("pvc-1")
    kernel.dm_resize("pvc-1", 2, 2 * SIZE)
    kernel.dm_remove("pvc-1", "/dev/dm-5")
    flags = [(nr, decode(buf)[1]) for nr, buf in dm]
    assert flags == [
        (kernel.DM_DEV_SUSPEND, kernel.DM_SUSPEND_FLAG),
        (kernel.DM_DEV_SUSPEND, 0),
        (kernel.DM_TABLE_LOAD, 0),
        (kernel.DM_DEV_SUSPEND, kernel.DM_SKIP_LOCKFS_FLAG),
        (kernel.DM_DEV_REMOVE, kernel.DM_DEFERRED_REMOVE),
    ]


class DeferredDm:
    """Device-mapper that defers each removal; the cancel message fails with cancel_error if set."""

    def __init__(self, cancel_error: int = 0) -> None:
        self.cancel_error = cancel_error
        self.calls: list[tuple[int, int, bytes]] = []

    def __call__(
        self, nr: int, name: str, flags: int = 0, data: bytes = b""
    ) -> tuple[int, int]:
        assert name == kernel.dm_name("pvc-1")
        self.calls.append((nr, flags, data))
        if nr == kernel.DM_TARGET_MSG and self.cancel_error:
            raise OSError(self.cancel_error, os.strerror(self.cancel_error))
        return 0, flags


def test_dm_remove_waits_for_the_last_close(
    events: tuple[socket.socket, list[int]], monkeypatch: pytest.MonkeyPatch
) -> None:
    peer, joined = events
    dm = DeferredDm()
    monkeypatch.setattr(kernel, "_dm", dm)
    peer.send(b"change@/devices/virtual/block/dm-5\0ACTION=change\0")
    peer.send(b"remove@/devices/virtual/block/dm-50\0ACTION=remove\0")
    peer.send(b"remove@/devices/virtual/block/dm-5\0ACTION=remove\0")
    kernel.dm_remove("pvc-1", "/dev/dm-5")
    assert joined == [kernel.NETLINK_KOBJECT_UEVENT, kernel.UEVENT_KERNEL]
    assert dm.calls == [(kernel.DM_DEV_REMOVE, kernel.DM_DEFERRED_REMOVE, b"")]


@pytest.mark.parametrize(
    ("cancel_error", "raised"),
    [
        (0, "dm-5 is still open"),
        (errno.ENXIO, ""),
        (errno.EBUSY, ""),
        (errno.EINVAL, "Invalid argument"),
    ],
)
@pytest.mark.usefixtures("events")
def test_dm_remove_cancels_at_the_deadline(
    monkeypatch: pytest.MonkeyPatch, cancel_error: int, raised: str
) -> None:
    dm = DeferredDm(cancel_error)
    monkeypatch.setattr(kernel, "_dm", dm)
    monkeypatch.setattr(kernel, "DM_REMOVE_TIMEOUT", 0.05)
    if raised:
        with pytest.raises(OSError, match=raised):
            kernel.dm_remove("pvc-1", "/dev/dm-5")
    else:
        kernel.dm_remove("pvc-1", "/dev/dm-5")
    assert dm.calls[1] == (
        kernel.DM_TARGET_MSG,
        0,
        b"\0" * 8 + b"@cancel_deferred_remove\0",
    )


class FakeLibc:
    def __init__(self, fail: str = "") -> None:
        self.fail = fail
        self.calls: list[tuple[str, tuple[object, ...]]] = []

    def _call(self, name: str, *args: object) -> int:
        self.calls.append((name, args))
        if name == self.fail or (
            self.fail == "remount"
            and len(args) == len(("source", "target", "fstype", "flags", "data"))
            and isinstance(args[3], int)
            and args[3] & kernel.MS_REMOUNT
        ):
            ctypes.set_errno(errno.EINVAL)
            return -1
        return 0

    def mount(self, *args: object) -> int:
        return self._call("mount", *args)

    def umount2(self, *args: object) -> int:
        return self._call("umount2", *args)


def test_bind_readonly_remounts(monkeypatch: pytest.MonkeyPatch) -> None:
    libc = FakeLibc()
    monkeypatch.setattr(kernel, "_libc", libc)
    kernel.bind("/a", "/b", readonly=True)
    kernel.bind("/a", "/c", readonly=False)
    flags = [args[3] for _, args in libc.calls]
    assert flags == [
        kernel.MS_BIND,
        kernel.MS_BIND | kernel.MS_REMOUNT | kernel.MS_RDONLY,
        kernel.MS_BIND,
    ]


def test_bind_undoes_itself_when_remount_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    libc = FakeLibc("remount")
    monkeypatch.setattr(kernel, "_libc", libc)
    with pytest.raises(OSError, match="Invalid argument"):
        kernel.bind("/a", "/b", readonly=True)
    assert libc.calls[-1] == ("umount2", (b"/b", 0))


def test_mount_failure_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(kernel, "_libc", FakeLibc("mount"))
    with pytest.raises(OSError, match="mount /dev/dm-0 on /x: Invalid argument"):
        kernel.mount("/dev/dm-0", "/x", "xfs", 0, "nouuid")


def test_mounts_parses_escaped_mount_points(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    info = tmp_path / "mountinfo"
    info.write_text(
        "36 35 98:0 / /mnt/a\\040b rw,noatime master:1 - xfs /dev/dm-0 rw\n"
        "37 35 98:0 / /var/lib/x rw shared:2 master:3 - xfs /dev/dm-1 rw,nouuid\n"
        "38 35 0:5 / /dev rw - devtmpfs devtmpfs rw\n"
        "39 35 0:5 /dm-2 /var/lib/blk rw - devtmpfs devtmpfs rw\n"
    )
    monkeypatch.setattr(kernel, "MOUNTINFO", info)
    assert kernel.mounts() == {
        "/mnt/a b": "/dev/dm-0",
        "/var/lib/x": "/dev/dm-1",
        "/dev": "devtmpfs",
        "/var/lib/blk": "/dev/dm-2",
    }


def test_flush_and_fitrim(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    requests: list[int] = []
    monkeypatch.setattr(
        kernel.fcntl, "ioctl", lambda _fd, req, _arg: requests.append(req)
    )
    (tmp_path / "f").write_bytes(b"x")
    kernel.flush(str(tmp_path / "f"))
    kernel.fitrim(str(tmp_path))
    assert requests == [0xC0185879]  # FITRIM
