# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Hannu Teulahti

"""An in-memory kernel and qemu-storage-daemon for the driver and CSI tests."""

import fcntl
import os
import shutil
import socket
import struct
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from qcow2_csi import driver as driver_mod
from qcow2_csi import kernel, store
from qcow2_csi.driver import Driver
from qcow2_csi.store import Store, virtual_size


def pytest_configure(config: pytest.Config) -> None:
    """Keep this run's files in a folder of its own.

    mutmut runs one pytest per CPU. In the folder they share by default, a run fails when another run removes the same
    old link first, and mutmut leaves its mutant unjudged.
    """
    parent = Path(tempfile.gettempdir())
    # A run that was killed could not remove its folder, so the next one does.
    for left in parent.glob("pytest-of-pid-*"):
        if not Path("/proc", left.name.split("-")[3]).exists():
            shutil.rmtree(left, ignore_errors=True)
    folder = tempfile.TemporaryDirectory(prefix=f"pytest-of-pid-{os.getpid()}-")
    config.option.basetemp = folder.name
    config.add_cleanup(folder.cleanup)


def header(size: int) -> bytes:
    return b"QFI\xfb" + b"\0" * 20 + struct.pack(">Q", size)


def fake_qemu_img(*args: str) -> None:
    """Write what qemu-img create and resize change: the header's virtual size."""
    match args:
        case ("create", "-q", "-f", "qcow2", path, size) | ("resize", "-q", path, size):
            Path(path).write_bytes(header(int(size)))
        case _:
            raise subprocess.CalledProcessError(1, args)


def reflink(dst: int, request: int, src: int) -> None:
    """Stand in for FICLONE, which tmpfs lacks."""
    assert request == fcntl.FICLONE
    with open(src, "rb", closefd=False) as s, open(dst, "wb", closefd=False) as d:
        shutil.copyfileobj(s, d)


@dataclass
class Dev:
    path: str
    index: int
    size: int
    suspended: bool = False


@dataclass
class FakeKernel:
    """nbd devices, device-mapper devices and mounts; `fail` names operations that raise OSError."""

    store: Store
    devs: dict[str, Dev] = field(default_factory=dict)
    nbd: dict[int, str] = field(default_factory=dict)
    mounted: dict[str, str] = field(default_factory=dict)
    log: list[tuple[object, ...]] = field(default_factory=list)
    fail: set[str] = field(default_factory=set)
    # One entry per handshake: the driver's end of the connection and the daemon's.
    socks: list[socket.socket] = field(default_factory=list)
    peers: list[socket.socket] = field(default_factory=list)
    # The kernel's own references to the sockets it was given: only a shutdown ends those connections.
    held: list[socket.socket] = field(default_factory=list)

    def _op(self, *entry: object) -> None:
        self.log.append(entry)
        if entry[0] in self.fail:
            raise OSError(16, f"{entry[0]} failed")

    def staged(self) -> dict[str, tuple[str, int | None]]:
        return {vid: (d.path, d.index) for vid, d in self.devs.items()}

    def nbd_backends(self) -> dict[str, int]:
        return {vid: index for index, vid in self.nbd.items()}

    def nbd_handshake(self, path: str, export: str) -> tuple[socket.socket, int, int]:
        assert path == FakeQsd.nbd_path
        self._op("handshake", export)
        mine, peer = socket.socketpair()
        peer.settimeout(0)  # reading an open connection fails instead of waiting
        self.socks.append(mine)
        self.peers.append(peer)
        return mine, virtual_size(self.store.volume(export)), 0x0D6D

    def sector_size(self, sock: socket.socket) -> int:
        assert sock is self.socks[-1]
        return kernel.SECTOR_SIZE

    def dm_create(self, vid: str, index: int, size: int) -> str:
        self._op("dm_create", vid, index, size)
        self.devs[vid] = Dev(f"/dev/dm-{len(self.log)}", index, size)
        return self.devs[vid].path

    def dm_remove(self, vid: str, dev: str) -> None:
        assert dev == self.devs[vid].path
        self._op("dm_remove", vid)
        del self.devs[vid]

    def dm_suspend(self, vid: str) -> None:
        self._op("dm_suspend", vid)
        self.devs[vid].suspended = True

    def dm_resume(self, vid: str) -> None:
        self._op("dm_resume", vid)
        self.devs[vid].suspended = False

    def dm_resize(self, vid: str, index: int, size: int) -> None:
        self._op("dm_resize", vid, index, size)
        self.devs[vid].size = size
        self.devs[vid].suspended = False

    def is_suspended(self, dev: str) -> bool:
        return next(d.suspended for d in self.devs.values() if d.path == dev)

    def mounts(self) -> dict[str, str]:
        return dict(self.mounted)

    def mount(self, source: str, target: str, *_args: object) -> None:
        self._op("mount", source, target)
        self.mounted[target] = source

    def bind(self, source: str, target: str, *, readonly: bool) -> None:
        self._op("bind", source, target, readonly)
        self.mounted[target] = self.mounted.get(source, source)

    def umount(self, target: str) -> None:
        self._op("umount", target)
        del self.mounted[target]

    def flush(self, dev: str) -> None:
        self._op("flush", dev)

    def fitrim(self, path: str) -> None:
        self._op("fitrim", path)


class FakeNbd:
    def __init__(self, k: FakeKernel) -> None:
        self.k = k

    def connect(
        self, sock: socket.socket, size: int, flags: int, backend: str, sector: int
    ) -> int:
        assert sock is self.k.socks[-1]
        assert sector == kernel.SECTOR_SIZE
        self.k._op("connect", backend, size, flags)
        self.k.held.append(sock.dup())
        index = max(self.k.nbd, default=-1) + 1
        self.k.nbd[index] = backend
        return index

    def reconfigure(
        self, index: int, backend: str, sock: socket.socket, size: int | None = None
    ) -> None:
        assert sock is self.k.socks[-1]
        self.k._op("reconfigure", index, backend, size)
        self.k.held.append(sock.dup())

    def disconnect(self, index: int) -> None:
        self.k._op("disconnect", index)
        del self.k.nbd[index]


class FakeQsd:
    nbd_path = "/run/qcow2-csi/nbd.sock"

    def __init__(self, k: FakeKernel) -> None:
        self.k = k
        self.exports: set[str] = set()

    def add(self, vid: str, path: str) -> None:
        self.k._op("export", vid, path)
        self.exports.add(vid)

    def remove(self, vid: str) -> None:
        self.k._op("unexport", vid)
        self.exports.discard(vid)

    def resize(self, vid: str, size: int) -> None:
        self.k._op("qsd_resize", vid, size)
        self.k.store.volume(vid).write_bytes(header(size))

    def quit(self) -> None:
        self.k._op("quit")


@pytest.fixture
def k(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeKernel:
    monkeypatch.setattr(store, "qemu_img", fake_qemu_img)
    monkeypatch.setattr(driver_mod, "qemu_img", fake_qemu_img)
    monkeypatch.setattr(store.fcntl, "ioctl", reflink)
    fake = FakeKernel(Store(tmp_path / "store"))
    for name in [
        "staged",
        "nbd_backends",
        "nbd_handshake",
        "sector_size",
        "dm_create",
        "dm_remove",
        "dm_suspend",
        "dm_resume",
        "dm_resize",
        "is_suspended",
        "mounts",
        "mount",
        "bind",
        "umount",
        "flush",
        "fitrim",
    ]:
        monkeypatch.setattr(kernel, name, getattr(fake, name))
    return fake


@pytest.fixture
def drv(k: FakeKernel) -> Driver:
    return Driver(k.store, FakeQsd(k), FakeNbd(k), "node-1")  # ty: ignore[invalid-argument-type]
