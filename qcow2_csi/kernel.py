# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Hannu Teulahti

"""The driver's own calls to the Linux kernel; no code of the kernel itself is here.

They do the NBD handshake, connect nbd devices over netlink, manage device-mapper devices, mount and trim.
"""

import ctypes
import errno
import fcntl
import hashlib
import os
import socket
import struct
import time
from pathlib import Path
from typing import Self
lazy from collections.abc import Callable

SYS_BLOCK = Path("/sys/block")
MAPPER_CONTROL = "/dev/mapper/control"
MOUNTINFO = Path("/proc/self/mountinfo")

# NBD fixed-newstyle negotiation, client side (NBD protocol, "Newstyle negotiation").
OPT_MAGIC = b"IHAVEOPT"
REP_MAGIC = 0x3E889045565A9
NBD_OPT_GO, NBD_REP_ACK, NBD_REP_INFO, NBD_INFO_EXPORT = 7, 1, 3, 0
NBD_REP_FLAG_ERROR = 1 << 31
FIXED_NEWSTYLE, NO_ZEROES = 1, 2


def _recv(sock: socket.socket, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            msg = "NBD server closed the connection"
            raise ConnectionError(msg)
        buf += chunk
    return buf


def _negotiate(sock: socket.socket, export: str) -> tuple[int, int]:
    magic, opt, hflags = struct.unpack(">8s8sH", _recv(sock, 18))
    if magic != b"NBDMAGIC" or opt != OPT_MAGIC or not hflags & FIXED_NEWSTYLE:
        msg = "not a fixed-newstyle NBD server"
        raise ConnectionError(msg)
    sock.sendall(struct.pack(">I", hflags & (FIXED_NEWSTYLE | NO_ZEROES)))
    name = export.encode()
    data = struct.pack(">I", len(name)) + name + struct.pack(">H", 0)
    sock.sendall(OPT_MAGIC + struct.pack(">II", NBD_OPT_GO, len(data)) + data)
    info = None
    while True:
        magic, _, rtype, length = struct.unpack(">QIII", _recv(sock, 20))
        payload = _recv(sock, length)
        if magic != REP_MAGIC:
            msg = "bad NBD reply magic"
            raise ConnectionError(msg)
        if rtype & NBD_REP_FLAG_ERROR:
            msg = f"NBD export {export}: error {rtype:#x} {payload!r}"
            raise ConnectionError(msg)
        if rtype == NBD_REP_ACK:
            break
        if (
            rtype == NBD_REP_INFO
            and struct.unpack(">H", payload[:2])[0] == NBD_INFO_EXPORT
        ):
            info = struct.unpack(">QH", payload[2:12])
    if info is None:
        msg = "NBD server sent no export information"
        raise ConnectionError(msg)
    return info


REQUEST_MAGIC, SIMPLE_REPLY_MAGIC = 0x25609513, 0x67446698
SECTOR_SIZE = 4096
XFS_SECTSIZE = 102  # offset of sb_sectsize in the XFS superblock


def sector_size(sock: socket.socket) -> int:
    """Read the export's first sector: an XFS made with smaller sectors needs a device with its sector size."""
    sock.sendall(struct.pack(">IHHQQI", REQUEST_MAGIC, 0, 0, 1, 0, 512))
    magic, error, _ = struct.unpack(">IIQ", _recv(sock, 16))
    if magic != SIMPLE_REPLY_MAGIC or error:
        msg = f"NBD read failed: magic {magic:#x}, error {error}"
        raise ConnectionError(msg)
    head = _recv(sock, 512)
    if head.startswith(b"XFSB"):
        return min(SECTOR_SIZE, struct.unpack_from(">H", head, XFS_SECTSIZE)[0])
    return SECTOR_SIZE


def nbd_handshake(path: str, export: str) -> tuple[socket.socket, int, int]:
    """Connect to the NBD server's Unix socket and select an export: (socket, size, transmission flags)."""
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.connect(path)
        size, flags = _negotiate(sock, export)
    except BaseException:
        sock.close()
        raise
    return sock, size, flags


# Generic netlink (linux/netlink.h, linux/genetlink.h, linux/nbd-netlink.h).
NETLINK_GENERIC, NLM_F_REQUEST, NLM_F_ACK, NLMSG_ERROR, NLA_F_NESTED = (
    16,
    1,
    4,
    2,
    0x8000,
)
GENL_ID_CTRL, CTRL_CMD_GETFAMILY, CTRL_ATTR_FAMILY_ID, CTRL_ATTR_FAMILY_NAME = (
    0x10,
    3,
    1,
    2,
)
NBD_CMD_CONNECT, NBD_CMD_DISCONNECT, NBD_CMD_RECONFIGURE = 1, 2, 3
(
    A_INDEX,
    A_SIZE,
    A_BLOCK_SIZE,
    A_SERVER_FLAGS,
    A_SOCKETS,
    A_DEAD_CONN_TIMEOUT,
    A_BACKEND,
) = 1, 2, 3, 5, 7, 8, 10
SOCK_ITEM, SOCK_FD = 1, 1
DEAD_CONN_TIMEOUT = 60  # seconds new I/O waits for a new server before failing


def nla(atype: int, payload: bytes) -> bytes:
    return (
        struct.pack("=HH", 4 + len(payload), atype)
        + payload
        + b"\0" * (-len(payload) % 4)
    )


def nla_u32(atype: int, value: int) -> bytes:
    return nla(atype, struct.pack("=I", value))


def nla_u64(atype: int, value: int) -> bytes:
    return nla(atype, struct.pack("=Q", value))


def nla_str(atype: int, value: str) -> bytes:
    return nla(atype, value.encode() + b"\0")


def nla_nest(atype: int, *attrs: bytes) -> bytes:
    return nla(atype | NLA_F_NESTED, b"".join(attrs))


def nla_parse(data: bytes) -> dict[int, bytes]:
    attrs = {}
    while len(data) >= 4:  # noqa: PLR2004 - attribute header size
        length, atype = struct.unpack_from("=HH", data)
        attrs[atype & ~NLA_F_NESTED] = data[4:length]
        data = data[(length + 3) & ~3 :]
    return attrs


class Events:
    """Netlink multicast groups (a bitmask), joined before the act whose event they carry, so it cannot be missed."""

    def __init__(
        self, protocol: int, groups: int, sock: socket.socket | None = None
    ) -> None:
        if sock is None:
            sock = socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, protocol)
            sock.bind((0, groups))
        self.sock = sock

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.sock.close()

    def wait(self, match: Callable[[bytes], bool], timeout: float, what: str) -> None:
        """Return at the first datagram match accepts; raise TimeoutError if none comes within timeout seconds."""
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            self.sock.settimeout(remaining)
            try:
                data = self.sock.recv(65536)
            except TimeoutError:
                break
            if match(data):
                return
        msg = f"{what}: no event within {timeout} seconds"
        raise TimeoutError(errno.ETIMEDOUT, msg)


class Genl:
    """One generic netlink family."""

    def __init__(self, family: str, sock: socket.socket | None = None) -> None:
        self.sock = sock or socket.socket(
            socket.AF_NETLINK, socket.SOCK_RAW, NETLINK_GENERIC
        )
        self.seq = 0
        self.family = GENL_ID_CTRL
        reply = self.request(CTRL_CMD_GETFAMILY, nla_str(CTRL_ATTR_FAMILY_NAME, family))
        self.family = struct.unpack("=H", reply[CTRL_ATTR_FAMILY_ID][:2])[0]

    def request(self, cmd: int, *attrs: bytes) -> dict[int, bytes]:
        """Send one command and return the attributes of its reply (empty for a bare acknowledgement)."""
        self.seq += 1
        body = struct.pack("=BBH", cmd, 1, 0) + b"".join(attrs)
        header = struct.pack(
            "=IHHII",
            16 + len(body),
            self.family,
            NLM_F_REQUEST | NLM_F_ACK,
            self.seq,
            0,
        )
        self.sock.send(header + body)
        result = {}
        while True:
            data = self.sock.recv(65536)
            while len(data) >= 16:  # noqa: PLR2004 - message header size
                length, mtype, _, seq, _ = struct.unpack_from("=IHHII", data)
                msg, data = data[16:length], data[(length + 3) & ~3 :]
                if seq != self.seq:
                    continue
                if mtype != NLMSG_ERROR:
                    result = nla_parse(msg[4:])
                    continue
                err = struct.unpack_from("=i", msg)[0]
                if err:
                    raise OSError(-err, f"netlink command {cmd}: {os.strerror(-err)}")
                return result


class Nbd:
    """Kernel nbd devices configured over netlink; each device's backend identifier is its volume ID."""

    def __init__(self, genl: Genl | None = None) -> None:
        self.genl = genl or Genl("nbd")

    def connect(
        self, sock: socket.socket, size: int, flags: int, backend: str, sector: int
    ) -> int:
        reply = self.genl.request(
            NBD_CMD_CONNECT,
            nla_u64(A_SIZE, size),
            nla_u64(A_BLOCK_SIZE, sector),
            nla_u64(A_SERVER_FLAGS, flags),
            nla_u64(A_DEAD_CONN_TIMEOUT, DEAD_CONN_TIMEOUT),
            nla_str(A_BACKEND, backend),
            nla_nest(A_SOCKETS, nla_nest(SOCK_ITEM, nla_u32(SOCK_FD, sock.fileno()))),
        )
        return struct.unpack("=I", reply[A_INDEX][:4])[0]

    def reconfigure(
        self, index: int, backend: str, sock: socket.socket, size: int | None = None
    ) -> None:
        """Replace the device's dead socket, and set a new size if given."""
        attrs = [nla_u32(A_INDEX, index), nla_str(A_BACKEND, backend)]
        if size is not None:
            attrs.append(nla_u64(A_SIZE, size))
        attrs.append(
            nla_nest(A_SOCKETS, nla_nest(SOCK_ITEM, nla_u32(SOCK_FD, sock.fileno())))
        )
        self.genl.request(NBD_CMD_RECONFIGURE, *attrs)

    def disconnect(self, index: int) -> None:
        self.genl.request(NBD_CMD_DISCONNECT, nla_u32(A_INDEX, index))


def nbd_backends() -> dict[str, int]:
    """Map volume ID -> nbd index for every configured nbd device."""
    return {
        (dev / "backend").read_text().strip(): int(dev.name[3:])
        for dev in SYS_BLOCK.glob("nbd*")
        if (dev / "backend").exists()
    }


def flush(dev: str) -> None:
    """Send a flush to a block device."""
    fd = os.open(dev, os.O_RDWR)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


# device-mapper (linux/dm-ioctl.h): struct dm_ioctl is 312 bytes, struct dm_target_spec 40.
DM_FMT = "=3I3IiIIIQ128s129s7x"
DM_SIZE, DM_SPEC_SIZE = 312, 40
DM_DEV_CREATE, DM_DEV_REMOVE, DM_DEV_SUSPEND, DM_TABLE_LOAD = 3, 4, 6, 9
DM_TARGET_MSG = 14
DM_SUSPEND_FLAG, DM_SKIP_LOCKFS_FLAG, DM_DEFERRED_REMOVE = 1 << 1, 1 << 10, 1 << 17
# Seconds an opener other than a mount, such as udev's probe after an unmount, has to close the device.
DM_REMOVE_TIMEOUT = 5
NETLINK_KOBJECT_UEVENT, UEVENT_KERNEL = 15, 1  # the kernel's own uevents, group 1
DM_PREFIX = "qcow2-csi-"
SECTOR = 512


def dm_name(volume_id: str) -> str:
    """Volume IDs reach 128 characters, device-mapper names 127; the UUID holds the ID."""
    return DM_PREFIX + hashlib.sha256(volume_id.encode()).hexdigest()[:32]


def _dm(
    nr: int, name: str, flags: int = 0, data: bytes = b"", uuid: str = ""
) -> tuple[int, int]:
    """Run one device-mapper ioctl; return the device number and the flags it reports."""
    header = struct.pack(
        DM_FMT,
        4,
        0,
        0,
        DM_SIZE + len(data),
        DM_SIZE,
        1 if data else 0,
        0,
        flags,
        0,
        0,
        0,
        name.encode(),
        uuid.encode(),
    )
    buf = bytearray(header + data)
    fd = os.open(MAPPER_CONTROL, os.O_RDWR)
    try:
        fcntl.ioctl(fd, (3 << 30) | (DM_SIZE << 16) | (0xFD << 8) | nr, buf)
    finally:
        os.close(fd)
    *_, flags, _event_nr, _padding, dev, _name, _uuid = struct.unpack_from(DM_FMT, buf)
    return dev, flags


def _dm_load(name: str, nbd_index: int, size: int) -> None:
    params = (
        f"{(SYS_BLOCK / f'nbd{nbd_index}' / 'dev').read_text().strip()} 0".encode()
        + b"\0"
    )
    params += b"\0" * (-len(params) % 8)
    spec = (
        struct.pack(
            "=QQiI16s", 0, size // SECTOR, 0, DM_SPEC_SIZE + len(params), b"linear"
        )
        + params
    )
    _dm(DM_TABLE_LOAD, name, data=spec)


def dm_create(volume_id: str, nbd_index: int, size: int) -> str:
    """Create and activate the volume's device, linear over the nbd device; return its /dev path."""
    name = dm_name(volume_id)
    dev, _ = _dm(DM_DEV_CREATE, name, uuid=volume_id)
    try:
        _dm_load(name, nbd_index, size)
        _dm(DM_DEV_SUSPEND, name)
    except BaseException:
        _dm(DM_DEV_REMOVE, name)
        raise
    return f"/dev/dm-{os.minor(dev)}"


def dm_resize(volume_id: str, nbd_index: int, size: int) -> None:
    name = dm_name(volume_id)
    _dm_load(name, nbd_index, size)
    _dm(DM_DEV_SUSPEND, name, DM_SKIP_LOCKFS_FLAG)


def dm_suspend(volume_id: str) -> None:
    """Freeze a mounted filesystem and wait for in-flight I/O; new I/O waits until resume."""
    _dm(DM_DEV_SUSPEND, dm_name(volume_id), DM_SUSPEND_FLAG)


def dm_resume(volume_id: str) -> None:
    _dm(DM_DEV_SUSPEND, dm_name(volume_id))


def dm_remove(volume_id: str, dev: str) -> None:
    """Remove the device at its last close, since udev probes it for a moment after an unmount.

    The kernel removes a device marked for deferred removal when its last opener closes it, and reports the removal
    as a uevent. A device still open at the deadline keeps its mark cleared and raises EBUSY.
    """
    name = dm_name(volume_id)
    removed = f"remove@/devices/virtual/block/{Path(dev).name}\0".encode()
    with Events(NETLINK_KOBJECT_UEVENT, UEVENT_KERNEL) as events:
        _, flags = _dm(DM_DEV_REMOVE, name, DM_DEFERRED_REMOVE)
        if not flags & DM_DEFERRED_REMOVE:
            return
        try:
            events.wait(lambda m: m.startswith(removed), DM_REMOVE_TIMEOUT, dev)
        except TimeoutError:
            cancel = struct.pack("=Q", 0) + b"@cancel_deferred_remove\0"
            try:
                _dm(DM_TARGET_MSG, name, data=cancel)
            except OSError as e:
                # ENXIO: removed since; EBUSY: being removed.
                if e.errno in {errno.ENXIO, errno.EBUSY}:
                    return
                raise
            msg = f"{dev} is still open after {DM_REMOVE_TIMEOUT} seconds"
            raise OSError(errno.EBUSY, msg) from None


def staged() -> dict[str, tuple[str, int | None]]:
    """Map volume ID -> (/dev/dm-N, nbd index) for every qcow2-csi device-mapper device."""
    found = {}
    for dev in SYS_BLOCK.glob("dm-*"):
        name = (dev / "dm" / "name").read_text().strip()
        if name.startswith(DM_PREFIX):
            nbd = [
                s.name for s in (dev / "slaves").iterdir() if s.name.startswith("nbd")
            ]
            found[(dev / "dm" / "uuid").read_text().strip()] = (
                f"/dev/{dev.name}",
                int(nbd[0][3:]) if nbd else None,
            )
    return found


def is_suspended(dev: str) -> bool:
    return (SYS_BLOCK / Path(dev).name / "dm" / "suspended").read_text().strip() == "1"


MS_RDONLY, MS_REMOUNT, MS_BIND = 1, 32, 4096
_libc = ctypes.CDLL(None, use_errno=True)
_libc.mount.argtypes = [
    ctypes.c_char_p,
    ctypes.c_char_p,
    ctypes.c_char_p,
    ctypes.c_ulong,
    ctypes.c_char_p,
]
_libc.umount2.argtypes = [ctypes.c_char_p, ctypes.c_int]


def _check(ret: int, what: str) -> None:
    if ret:
        err = ctypes.get_errno()
        raise OSError(err, f"{what}: {os.strerror(err)}")


def mount(
    source: str,
    target: str,
    fstype: str | None = None,
    flags: int = 0,
    data: str | None = None,
) -> None:
    ret = _libc.mount(
        source.encode(),
        target.encode(),
        fstype and fstype.encode(),
        flags,
        data and data.encode(),
    )
    _check(ret, f"mount {source} on {target}")


def bind(source: str, target: str, *, readonly: bool) -> None:
    mount(source, target, flags=MS_BIND)
    if readonly:
        try:
            mount("none", target, flags=MS_BIND | MS_REMOUNT | MS_RDONLY)
        except OSError:
            umount(target)
            raise


def umount(target: str) -> None:
    _check(_libc.umount2(target.encode(), 0), f"unmount {target}")


def mounts() -> dict[str, str]:
    """Map mount point -> mount source."""
    found = {}
    for line in MOUNTINFO.read_text().splitlines():
        fields = line.split()
        point = fields[4].encode().decode("unicode_escape")
        fstype, source = fields[fields.index("-") + 1 : fields.index("-") + 3]
        # A Block volume's bind mount is of a file in devtmpfs: report the device it is.
        found[point] = (
            "/dev" + fields[3] if fstype == "devtmpfs" and fields[3] != "/" else source
        )
    return found


def fitrim(path: str) -> None:
    """Discard the free space of the filesystem mounted at path."""
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.ioctl(
            fd,
            (3 << 30) | (24 << 16) | (ord("X") << 8) | 121,
            struct.pack("=QQQ", 0, 2**64 - 1, 0),
        )
    finally:
        os.close(fd)
