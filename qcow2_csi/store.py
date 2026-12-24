# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Hannu Teulahti

"""The store folder: volumes/ID.qcow2 and snapshots/ID.qcow2, standalone qcow2 files sharing data only by reflink."""

import contextlib
import fcntl
import os
import re
import socket
import struct
import subprocess
import threading
lazy from collections.abc import Callable
lazy from pathlib import Path

MIB = 1 << 20
SOURCE_XATTR = "user.qcow2-csi.source"
ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
QCOW2_HEADER = ">24xQ"  # the virtual size, at byte 24


def valid_id(name: str) -> bool:
    return bool(ID_RE.fullmatch(name))


def round_mib(size: int) -> int:
    return -(-size // MIB) * MIB


def virtual_size(path: Path) -> int:
    """Return the image's virtual size from its qcow2 header."""
    with path.open("rb") as f:
        header = f.read(struct.calcsize(QCOW2_HEADER))
    if len(header) < struct.calcsize(QCOW2_HEADER) or header[:4] != b"QFI\xfb":
        msg = f"{path} is not a qcow2 image"
        raise ValueError(msg)
    return struct.unpack(QCOW2_HEADER, header)[0]


def qemu_img(*args: str) -> None:
    subprocess.run(["qemu-img", *args], check=True)  # noqa: S603, S607 - fixed program


def reflink(source: Path, path: Path) -> None:
    with source.open("rb") as src, path.open("wb") as dst:
        fcntl.ioctl(dst.fileno(), fcntl.FICLONE, src.fileno())


class Store:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.volumes = root / "volumes"
        self.snapshots = root / "snapshots"
        for d in (self.volumes, self.snapshots):
            d.mkdir(parents=True, exist_ok=True)

    def _open(self, name: str) -> int:
        return os.open(self.root / name, os.O_RDWR | os.O_CREAT, 0o600)

    def lock(self) -> int:
        """Hold the store for this process's lifetime; block while another driver holds it, after telling it."""
        takeover = self._takeover()
        try:
            self._announce()
            fd = self._open("lock")
            fcntl.flock(fd, fcntl.LOCK_EX)
        finally:
            os.close(takeover)
        for d in (self.volumes, self.snapshots):
            for leftover in d.glob(".*"):  # a create that did not finish
                leftover.unlink()
        return fd

    def _takeover(self) -> int:
        fd = self._open("takeover")
        fcntl.flock(fd, fcntl.LOCK_EX)
        return fd

    def _announce(self) -> None:
        """Wake the driver that holds the store, if one listens; it then finds takeover_pending true."""
        with (
            socket.socket(socket.AF_UNIX) as sock,
            contextlib.suppress(FileNotFoundError, ConnectionRefusedError),
        ):
            sock.connect(str(self.root / "takeover.sock"))

    def watch_takeover(self, wake: Callable[[], object]) -> None:
        """Call wake each time a replacement driver announces itself."""
        path = self.root / "takeover.sock"
        path.unlink(missing_ok=True)
        listener = socket.socket(socket.AF_UNIX)
        listener.bind(str(path))
        listener.listen()

        def accept() -> None:
            while True:
                conn, _ = listener.accept()
                conn.close()
                wake()

        threading.Thread(target=accept, daemon=True).start()

    def takeover_pending(self) -> bool:
        fd = self._open("takeover")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        finally:
            os.close(fd)
        return False

    def volume(self, volume_id: str) -> Path:
        return self.volumes / f"{volume_id}.qcow2"

    def snapshot(self, snapshot_id: str) -> Path:
        return self.snapshots / f"{snapshot_id}.qcow2"

    @staticmethod
    def _build(path: Path, build: Callable[[Path], None]) -> None:
        tmp = path.with_name("." + path.name)
        try:
            build(tmp)
            tmp.rename(path)
        finally:
            tmp.unlink(missing_ok=True)

    def create(self, path: Path, size: int) -> None:
        self._build(
            path,
            lambda tmp: qemu_img("create", "-q", "-f", "qcow2", str(tmp), str(size)),
        )

    def clone(self, source: Path, path: Path, size: int) -> None:
        """Reflink-copy an image to a new volume of the given size, which is at least the image's."""

        def build(tmp: Path) -> None:
            reflink(source, tmp)
            if size != virtual_size(tmp):
                qemu_img("resize", "-q", str(tmp), str(size))

        self._build(path, build)

    def capture(self, source: Path, path: Path, volume_id: str) -> None:
        """Reflink-copy a volume's image to a snapshot that records the volume."""

        def build(tmp: Path) -> None:
            reflink(source, tmp)
            os.setxattr(tmp, SOURCE_XATTR, volume_id.encode())

        self._build(path, build)

    @staticmethod
    def source_of(snapshot: Path) -> str:
        return os.getxattr(snapshot, SOURCE_XATTR).decode()
