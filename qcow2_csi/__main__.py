# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Hannu Teulahti

"""Take the store, take over staged volumes, serve CSI, trim, and hand over on SIGTERM."""

import http.server
import logging
import os
import re
import signal
import sys
import threading
from concurrent import futures
from pathlib import Path
from typing import override

import grpc

from . import csi, kernel
from .driver import Driver
from .gen import csi_pb2_grpc as rpc
from .qsd import Qsd
from .store import Store

log = logging.getLogger("qcow2_csi")
STORE = Path("/var/mnt/qcow2-csi")
RUNDIR = Path("/run/qcow2-csi")
SOCKET = Path(f"/var/lib/kubelet/plugins/{csi.DRIVER}/csi.sock")
POD_SOCKET = Path("/csi/csi.sock")  # the sidecars of this pod
SHUTDOWN_PORT = 9808
UNITS = {"h": 3600, "m": 60, "s": 1}


def duration(text: str) -> int:
    """Return the seconds in a duration such as 24h, 90m, 300s or 1h30m."""
    seconds = 0
    if re.fullmatch(r"(?:\d+[hms])+", text):
        seconds = sum(int(n) * UNITS[u] for n, u in re.findall(r"(\d+)([hms])", text))
    if not seconds:
        msg = f"TRIM_INTERVAL {text!r} is not a duration such as 24h, 90m or 300s"
        raise ValueError(msg)
    return seconds


def daemon_died(code: int) -> None:
    log.error("qemu-storage-daemon exited with %s", code)
    os._exit(1)


def wait_drained(driver: Driver) -> None:
    """Wait for every staged volume to be unstaged, unless a replacement driver is taking over.

    Each unstage and each replacement's announcement wakes the wait; kubelet's termination grace period ends it.
    """
    with driver.activity:
        while kernel.staged() and not driver.store.takeover_pending():
            driver.activity.wait()


def wait_handler(driver: Driver) -> type[http.server.BaseHTTPRequestHandler]:
    """Build the HTTP handler that preStop hooks call to wait for the driver to drain."""

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            wait_drained(driver)
            self.send_response(200)
            self.end_headers()

        @override
        def log_message(self, format: str, *args: object) -> None:
            log.info("shutdown wait: %s %s", self.address_string(), format % args)

    return Handler


def serve(driver: Driver, trim_interval: int, stop: threading.Event) -> None:
    server = grpc.server(futures.ThreadPoolExecutor(max_workers=4))
    rpc.add_IdentityServicer_to_server(csi.Identity(driver), server)
    rpc.add_ControllerServicer_to_server(csi.Controller(driver), server)
    rpc.add_NodeServicer_to_server(csi.Node(driver), server)
    for socket in (SOCKET, POD_SOCKET):
        socket.parent.mkdir(parents=True, exist_ok=True)
        socket.unlink(missing_ok=True)
        server.add_insecure_port(f"unix://{socket}")
    driver.store.watch_takeover(driver.wake)
    httpd = http.server.ThreadingHTTPServer(("", SHUTDOWN_PORT), wait_handler(driver))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    server.start()
    log.info(
        "serving %s %s on %s, trim every %ss",
        csi.DRIVER,
        csi.VERSION,
        SOCKET,
        trim_interval,
    )
    while not stop.wait(trim_interval):
        with driver.lock:
            driver.trim()
    log.info("stopping: waiting for staged volumes to unstage")
    wait_drained(driver)
    httpd.shutdown()
    httpd.server_close()
    log.info("stopping: finishing calls in progress")
    server.stop(grace=20).wait()
    with driver.lock:
        driver.handover()
    log.info("handed over; exiting")


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        stream=sys.stderr,
    )
    trim_interval = duration(os.environ.get("TRIM_INTERVAL", "24h"))
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    store = Store(STORE)
    log.info("waiting for the store lock, held while another driver serves")
    store.lock()
    qsd = Qsd(RUNDIR)
    qsd.watch(daemon_died)
    driver = Driver(store, qsd, kernel.Nbd(), os.environ["NODE_NAME"])
    with driver.lock:
        driver.recover()
    serve(driver, trim_interval, stop)


if __name__ == "__main__":
    main()
