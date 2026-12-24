# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Hannu Teulahti
import http.server
import os
import signal
import threading
import urllib.request
lazy from pathlib import Path

import grpc
import pytest
from conftest import FakeKernel, header
from hypothesis import given
from hypothesis import strategies as st

from qcow2_csi import __main__ as main_mod
from qcow2_csi.gen import csi_pb2 as pb
from qcow2_csi.gen import csi_pb2_grpc as rpc
from qcow2_csi.store import Store
lazy from qcow2_csi.driver import Driver

OK = 200


@given(st.integers(0, 99), st.integers(0, 99), st.integers(0, 99))
def test_duration(h: int, m: int, s: int) -> None:
    text = f"{h}h{m}m{s}s"
    if h or m or s:
        assert main_mod.duration(text) == h * 3600 + m * 60 + s
    else:
        with pytest.raises(ValueError, match="not a duration"):
            main_mod.duration(text)


@pytest.mark.parametrize("text", ["", "24", "1d", "h", "-5s", "5 s"])
def test_duration_refuses(text: str) -> None:
    with pytest.raises(ValueError, match="not a duration"):
        main_mod.duration(text)


def test_serve_trims_and_hands_over(
    drv: Driver, k: FakeKernel, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sock = tmp_path / "plugins" / "csi.sock"
    monkeypatch.setattr(main_mod, "SOCKET", sock)
    pod_sock = tmp_path / "pod" / "csi.sock"
    monkeypatch.setattr(main_mod, "POD_SOCKET", pod_sock)
    monkeypatch.setattr(main_mod, "SHUTDOWN_PORT", 0)
    sock.parent.mkdir()
    sock.write_text("left by the previous driver")
    stop = threading.Event()
    trimmed = threading.Event()
    monkeypatch.setattr(drv, "trim", trimmed.set)
    server = threading.Thread(target=main_mod.serve, args=(drv, 0.01, stop))
    server.start()
    assert trimmed.wait(5)
    for path in (sock, pod_sock):
        with grpc.insecure_channel(f"unix://{path}") as channel:
            info = rpc.IdentityStub(channel).GetPluginInfo(
                pb.GetPluginInfoRequest(), timeout=5
            )
        assert info.name == "qcow2.csi.hannut.github.io"
    stop.set()
    server.join(30)
    assert ("quit",) in k.log


def test_wait_drained_returns_without_staged_volumes(
    drv: Driver, monkeypatch: pytest.MonkeyPatch
) -> None:
    def never_wait() -> bool:
        msg = "waited"
        raise AssertionError(msg)

    monkeypatch.setattr(drv.activity, "wait", never_wait)
    main_mod.wait_drained(drv)


def test_serve_waits_for_staged_volume_to_unstage(
    drv: Driver, k: FakeKernel, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sock = tmp_path / "csi.sock"
    monkeypatch.setattr(main_mod, "SOCKET", sock)
    monkeypatch.setattr(main_mod, "POD_SOCKET", tmp_path / "pod" / "csi.sock")
    monkeypatch.setattr(main_mod, "SHUTDOWN_PORT", 0)
    k.store.volume("pvc-1").write_bytes(header(300 * (1 << 20)))
    drv.attach("pvc-1")
    stop = threading.Event()
    trimmed = threading.Event()
    waiting = threading.Event()
    monkeypatch.setattr(drv, "trim", trimmed.set)
    takeover_pending = drv.store.takeover_pending

    def pending() -> bool:
        waiting.set()
        return takeover_pending()

    monkeypatch.setattr(drv.store, "takeover_pending", pending)
    server = threading.Thread(target=main_mod.serve, args=(drv, 0.01, stop))
    server.start()
    assert trimmed.wait(5)
    stop.set()
    assert waiting.wait(5)
    with grpc.insecure_channel(f"unix://{sock}") as channel:
        info = rpc.IdentityStub(channel).GetPluginInfo(
            pb.GetPluginInfoRequest(), timeout=5
        )
        assert info.name == "qcow2.csi.hannut.github.io"
        rpc.NodeStub(channel).NodeUnstageVolume(
            pb.NodeUnstageVolumeRequest(
                volume_id="pvc-1", staging_target_path="/stage/pvc-1"
            ),
            timeout=5,
        )
    server.join(5)
    assert not server.is_alive()
    assert k.devs == {}
    assert ("quit",) in k.log


def test_serve_hands_over_when_replacement_driver_waits(
    drv: Driver, k: FakeKernel, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sock = tmp_path / "csi.sock"
    monkeypatch.setattr(main_mod, "SOCKET", sock)
    monkeypatch.setattr(main_mod, "POD_SOCKET", tmp_path / "pod" / "csi.sock")
    monkeypatch.setattr(main_mod, "SHUTDOWN_PORT", 0)
    k.store.volume("pvc-1").write_bytes(header(300 * (1 << 20)))
    drv.attach("pvc-1")
    monkeypatch.setattr(drv.store, "takeover_pending", lambda: True)
    stop = threading.Event()
    trimmed = threading.Event()
    monkeypatch.setattr(drv, "trim", trimmed.set)
    server = threading.Thread(target=main_mod.serve, args=(drv, 0.01, stop))
    server.start()
    assert trimmed.wait(5)
    stop.set()
    server.join(5)
    assert not server.is_alive()
    assert "pvc-1" in k.devs
    assert ("quit",) in k.log


def test_shutdown_endpoint_returns_when_nothing_staged(drv: Driver) -> None:
    httpd = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0), main_mod.wait_handler(drv)
    )
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{httpd.server_address[1]}/wait"
        with urllib.request.urlopen(url, timeout=5) as response:
            assert response.status == OK
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_serve_hands_over_when_replacement_driver_announces_itself(
    drv: Driver, k: FakeKernel, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(main_mod, "SOCKET", tmp_path / "csi.sock")
    monkeypatch.setattr(main_mod, "POD_SOCKET", tmp_path / "pod" / "csi.sock")
    monkeypatch.setattr(main_mod, "SHUTDOWN_PORT", 0)
    k.store.volume("pvc-1").write_bytes(header(300 * (1 << 20)))
    drv.attach("pvc-1")
    held = drv.store.lock()
    stop = threading.Event()
    trimmed = threading.Event()
    waiting = threading.Event()
    monkeypatch.setattr(drv, "trim", trimmed.set)
    takeover_pending = drv.store.takeover_pending

    def pending() -> bool:
        waiting.set()
        return takeover_pending()

    monkeypatch.setattr(drv.store, "takeover_pending", pending)
    server = threading.Thread(target=main_mod.serve, args=(drv, 0.01, stop))
    server.start()
    assert trimmed.wait(5)
    stop.set()
    assert waiting.wait(5)
    acquired: list[int] = []
    replacement = threading.Thread(
        target=lambda: acquired.append(Store(drv.store.root).lock())
    )
    replacement.start()
    try:
        server.join(5)
        assert not server.is_alive()
        assert "pvc-1" in k.devs
        assert ("quit",) in k.log
    finally:
        os.close(held)
    replacement.join(5)
    os.close(acquired[0])


def test_shutdown_endpoint_waits_for_staged_volume_to_unstage(
    drv: Driver, k: FakeKernel
) -> None:
    k.store.volume("pvc-1").write_bytes(header(300 * (1 << 20)))
    drv.attach("pvc-1")
    httpd = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0), main_mod.wait_handler(drv)
    )
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    result: list[int] = []
    url = f"http://127.0.0.1:{httpd.server_address[1]}/wait"

    def get() -> None:
        with urllib.request.urlopen(url, timeout=5) as response:
            result.append(response.status)

    request = threading.Thread(target=get)
    request.start()
    try:
        request.join(0.2)
        assert request.is_alive()
        drv.detach("pvc-1")
        request.join(5)
        assert not request.is_alive()
        assert result == [OK]
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.mark.usefixtures("k")
def test_main_takes_store_then_serves(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(main_mod, "STORE", tmp_path / "store")
    monkeypatch.setattr(main_mod.Store, "lock", lambda _self: calls.append("lock"))

    class Qsd:
        def __init__(self, _rundir: Path) -> None:
            calls.append("qsd")

        def watch(self, on_exit: object) -> None:
            assert on_exit is main_mod.daemon_died

    monkeypatch.setattr(main_mod, "Qsd", Qsd)
    monkeypatch.setattr(main_mod.kernel, "Nbd", lambda: None)
    monkeypatch.setattr(
        main_mod.Driver, "recover", lambda _self: calls.append("recover")
    )
    monkeypatch.setattr(
        main_mod,
        "serve",
        lambda _d, interval, stop: calls.append(f"serve {interval} {stop.is_set()}"),
    )
    monkeypatch.setenv("NODE_NAME", "node-1")
    monkeypatch.setenv("TRIM_INTERVAL", "90m")
    previous = signal.getsignal(signal.SIGTERM)
    try:
        main_mod.main()
        handler = signal.getsignal(signal.SIGTERM)
        assert callable(handler)
        handler(signal.SIGTERM, None)
    finally:
        signal.signal(signal.SIGTERM, previous)
    assert calls == ["lock", "qsd", "recover", "serve 5400 False"]


def test_daemon_death_exits(monkeypatch: pytest.MonkeyPatch) -> None:
    codes: list[int] = []
    monkeypatch.setattr(main_mod.os, "_exit", codes.append)
    main_mod.daemon_died(-9)
    assert codes == [1]
