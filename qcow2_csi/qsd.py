# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Hannu Teulahti

"""The qemu-storage-daemon child: one NBD export per staged volume, controlled over QMP."""

import hashlib
import json
import socket
import subprocess
import threading
from pathlib import Path
from typing import Any
lazy from collections.abc import Callable

QSD = "qemu-storage-daemon"


class QmpError(Exception):
    pass


def node_name(volume_id: str) -> str:
    """Return the QEMU node name of a volume; node names are at most 31 characters, volume IDs longer."""
    return "v" + hashlib.sha256(volume_id.encode()).hexdigest()[:30]


class Qsd:
    def __init__(self, rundir: Path) -> None:
        self.nbd_path = str(rundir / "nbd.sock")
        Path(self.nbd_path).unlink(missing_ok=True)
        listener = socket.socket(socket.AF_UNIX)
        listener.bind(self.nbd_path)
        listener.listen()
        qmp, child = socket.socketpair()
        self.proc = subprocess.Popen(  # noqa: S603 - fixed arguments
            [
                QSD,
                "--chardev",
                f"socket,id=qmp,fd={child.fileno()}",
                "--monitor",
                "chardev=qmp",
                "--nbd-server",
                f"addr.type=fd,addr.str={listener.fileno()}",
            ],
            pass_fds=(child.fileno(), listener.fileno()),
        )
        child.close()
        listener.close()
        self.file = qmp.makefile("rwb")
        self.lock = threading.Lock()
        self.events: list[dict[str, Any]] = []
        self.stopping = threading.Event()
        self._read()  # greeting
        self.cmd("qmp_capabilities")

    def _read(self) -> dict[str, Any]:
        try:
            return json.loads(self.file.readline())
        # Its last line is empty or cut off, or it died with input it had not read.
        except (json.JSONDecodeError, ConnectionResetError) as e:
            msg = "qemu-storage-daemon closed QMP"
            raise QmpError(msg) from e

    def cmd(self, command: str, /, **args: object) -> Any:  # noqa: ANN401 - QMP returns any JSON value
        with self.lock:
            self.file.write(
                json.dumps({"execute": command, "arguments": args}).encode() + b"\n"
            )
            self.file.flush()
            while True:
                msg = self._read()
                if "event" in msg:
                    self.events.append(msg)
                elif "error" in msg:
                    error = f"{command}: {msg['error']['desc']}"
                    raise QmpError(error)
                else:
                    return msg["return"]

    def _wait_export_deleted(self) -> None:
        """Wait for BLOCK_EXPORT_DELETED; the driver lock lets one export go at a time."""
        with self.lock:
            while not any(m["event"] == "BLOCK_EXPORT_DELETED" for m in self.events):
                self.events.append(self._read())
            self.events.clear()

    def add(self, volume_id: str, path: str) -> None:
        node = node_name(volume_id)
        self.cmd(
            "blockdev-add",
            driver="qcow2",
            file={
                "driver": "file",
                "filename": path,
                "aio": "native",
                "cache": {"direct": True},
            },
            **{"node-name": node, "discard": "unmap", "detect-zeroes": "unmap"},
        )
        try:
            self._export(volume_id)
        except QmpError:
            self.cmd("blockdev-del", **{"node-name": node})
            raise

    def _export(self, volume_id: str) -> None:
        node = node_name(volume_id)
        self.cmd(
            "block-export-add",
            type="nbd",
            id=node,
            name=volume_id,
            writable=True,
            **{"node-name": node},
        )

    def _unexport(self, volume_id: str) -> None:
        node = node_name(volume_id)
        if node in {e["id"] for e in self.cmd("query-block-exports")}:
            self.cmd("block-export-del", id=node, mode="hard")
            self._wait_export_deleted()

    def remove(self, volume_id: str) -> None:
        self._unexport(volume_id)
        node = node_name(volume_id)
        if node in {n["node-name"] for n in self.cmd("query-named-block-nodes")}:
            self.cmd("blockdev-del", **{"node-name": node})

    def resize(self, volume_id: str, size: int) -> None:
        """Grow the image; the NBD server refuses a resize while exported, so the export goes and comes back."""
        self._unexport(volume_id)
        try:
            self.cmd("block_resize", size=size, **{"node-name": node_name(volume_id)})
        finally:
            self._export(volume_id)

    def watch(self, on_exit: Callable[[int], object]) -> None:
        """Call on_exit if the daemon dies while the driver still needs it."""

        def wait() -> None:
            code = self.proc.wait()
            if not self.stopping.is_set():
                on_exit(code)

        threading.Thread(target=wait, daemon=True).start()

    def quit(self) -> None:
        self.stopping.set()
        self.cmd("quit")
        self.proc.wait()
