# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Hannu Teulahti

"""Node-local volume state: the daemon, the nbd sockets handed to the kernel, and one lock for every change."""

import logging
import socket
import threading
from contextlib import contextmanager
from pathlib import Path
lazy from collections.abc import Generator

from . import kernel
from .store import qemu_img
lazy from .qsd import Qsd
lazy from .store import Store

log = logging.getLogger(__name__)


class InUseError(Exception):
    pass


class Driver:
    def __init__(self, store: Store, qsd: Qsd, nbd: kernel.Nbd, node_id: str) -> None:
        self.store, self.qsd, self.nbd, self.node_id = store, qsd, nbd, node_id
        self.lock = threading.RLock()
        self.activity = threading.Condition(self.lock)
        self.socks: dict[str, socket.socket] = {}

    def _connect(self, vid: str) -> tuple[socket.socket, int, int]:
        sock, size, flags = kernel.nbd_handshake(self.qsd.nbd_path, vid)
        self.socks[vid] = sock
        return sock, size, flags

    def _close(self, vid: str) -> None:
        sock = self.socks.pop(vid, None)
        if sock:
            sock.close()

    def attach(self, vid: str) -> str:
        """Export the image, connect an nbd device to it, put the device-mapper device on top; return its path."""
        self.qsd.add(vid, str(self.store.volume(vid)))
        try:
            sock, size, flags = self._connect(vid)
            index = self.nbd.connect(sock, size, flags, vid, kernel.sector_size(sock))
            try:
                return kernel.dm_create(vid, index, size)
            except BaseException:
                self.nbd.disconnect(index)
                raise
        except BaseException:
            self._close(vid)
            self.qsd.remove(vid)
            raise

    def wake(self) -> None:
        """Wake the threads waiting on activity: a volume went, or a replacement driver announced itself."""
        with self.activity:
            self.activity.notify_all()

    def detach(self, vid: str) -> None:
        """Undo attach, each step only if present."""
        dev = kernel.staged().get(vid, (None, None))[0]
        if dev is not None:
            try:
                kernel.dm_remove(vid, dev)
            except OSError as e:
                msg = f"volume {vid} is still in use: {e}"
                raise InUseError(msg) from e
        index = kernel.nbd_backends().get(vid)
        if index is not None:
            self.nbd.disconnect(index)
        self._close(vid)
        self.qsd.remove(vid)
        self.wake()

    def _reconnect(self, vid: str, index: int, size: int | None = None) -> None:
        """Give an nbd device whose socket is dead a new connection to the export."""
        sock, _, _ = self._connect(vid)
        self.nbd.reconfigure(index, vid, sock, size)

    def _drop_connection(self, vid: str) -> None:
        """Shut the nbd socket down: the kernel marks it dead and holds new I/O until a reconnect."""
        sock = self.socks.pop(vid, None)
        if sock:
            sock.shutdown(socket.SHUT_RDWR)
            sock.close()

    @contextmanager
    def quiesced(self, vid: str) -> Generator[None]:
        """Hold a staged volume with I/O drained, filesystem frozen and qcow2 metadata on disk."""
        dev, index = kernel.staged().get(vid, (None, None))
        if dev is None:
            yield
            return
        kernel.dm_suspend(vid)
        try:
            kernel.flush(f"/dev/nbd{index}")
            yield
        finally:
            kernel.dm_resume(vid)

    def grow(self, vid: str, size: int) -> None:
        dev, index = kernel.staged().get(vid, (None, None))
        if dev is None or index is None:
            qemu_img("resize", "-q", str(self.store.volume(vid)), str(size))
            return
        kernel.dm_suspend(vid)
        try:
            try:
                self._drop_connection(vid)
                self.qsd.resize(vid, size)
                self._reconnect(vid, index, size)
            except BaseException:
                self._close(vid)
                self._reconnect(vid, index)
                raise
            kernel.dm_resize(vid, index, size)
        except BaseException:
            kernel.dm_resume(vid)
            raise

    def recover(self) -> None:
        """Take over the volumes a previous driver left staged."""
        for vid, (dev, index) in kernel.staged().items():
            if index is None or not self.store.volume(vid).exists():
                log.error(
                    "staged volume %s has no nbd device or image; leaving it", vid
                )
                continue
            self.qsd.add(vid, str(self.store.volume(vid)))
            self._reconnect(vid, index)
            if kernel.is_suspended(dev):
                kernel.dm_resume(vid)
            log.info("took over volume %s (%s on nbd%d)", vid, dev, index)
        staged = kernel.staged()
        for vid, index in kernel.nbd_backends().items():
            if vid not in staged:
                log.info("disconnecting nbd%d of unstaged volume %s", index, vid)
                self.nbd.disconnect(index)

    def handover(self) -> None:
        """Leave every staged volume for the next driver with no request in flight."""
        for vid in kernel.staged():
            kernel.dm_suspend(vid)
            try:
                self._drop_connection(vid)
            finally:
                kernel.dm_resume(vid)
        self.qsd.quit()

    def trim(self) -> None:
        mounts = kernel.mounts()
        for vid, (dev, _) in kernel.staged().items():
            point = next(
                (p for p, s in mounts.items() if s == dev and Path(p).is_dir()), None
            )
            if point is None:
                continue
            try:
                kernel.fitrim(point)
            except OSError as e:
                log.warning("trim %s: %s", vid, e)
            else:
                log.info("trimmed %s", vid)
