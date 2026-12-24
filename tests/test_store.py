# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Hannu Teulahti
import os
import socket
import stat
import subprocess
import threading
from pathlib import Path

import pytest
from conftest import FakeKernel, header
from hypothesis import given
from hypothesis import strategies as st

from qcow2_csi import store
from qcow2_csi.store import MIB, Store


@pytest.fixture
def st_(k: FakeKernel) -> Store:
    return k.store


@given(st.text(max_size=120))
def test_valid_id_is_a_safe_file_name(name: str) -> None:
    if store.valid_id(name):
        assert "/" not in name
        assert not name.startswith(".")
        assert len(name) <= 100  # noqa: PLR2004


@given(st.integers(0, 1 << 50))
def test_round_mib(size: int) -> None:
    rounded = store.round_mib(size)
    assert rounded % MIB == 0
    assert size <= rounded < size + MIB


def test_killed_create_is_removed_on_next_start(
    st_: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    built: list[Path] = []

    def fail(*args: str) -> None:
        built.append(Path(args[-2]))
        raise subprocess.CalledProcessError(1, args)

    monkeypatch.setattr(store, "qemu_img", fail)
    with pytest.raises(subprocess.CalledProcessError):
        st_.create(st_.volume("pvc-1"), MIB)
    built[0].write_bytes(b"half")  # what a driver killed mid-create leaves
    os.close(st_.lock())
    assert list(st_.volumes.iterdir()) == []


def test_unfinished_creates_are_removed(tmp_path: Path) -> None:
    (tmp_path / "volumes").mkdir()
    (tmp_path / "volumes" / ".pvc-1.qcow2").write_bytes(b"partial")
    (tmp_path / "volumes" / "pvc-2.qcow2").write_bytes(header(MIB))
    s = Store(tmp_path)
    assert (
        s.volumes / ".pvc-1.qcow2"
    ).exists()  # it may belong to the driver that holds the lock
    s.lock()
    assert sorted(p.name for p in s.volumes.iterdir()) == ["pvc-2.qcow2"]


def test_lock_announces_a_replacement_driver(tmp_path: Path) -> None:
    first, second = Store(tmp_path), Store(tmp_path)
    fd = first.lock()
    announced = threading.Event()
    before = threading.enumerate()
    first.watch_takeover(announced.set)
    # A driver that handed over must exit, which lets go of the lock.
    assert [t.daemon for t in threading.enumerate() if t not in before] == [True]
    acquired: list[int] = []
    waiter = threading.Thread(target=lambda: acquired.append(second.lock()))
    waiter.start()
    try:
        assert announced.wait(5)
        assert first.takeover_pending()
        assert acquired == []
    finally:
        os.close(fd)
    waiter.join(5)
    assert not waiter.is_alive()
    assert len(acquired) == 1
    assert not first.takeover_pending()
    os.close(acquired[0])
    # Drivers of every version meet at these names.
    modes = {p.name: stat.filemode(p.stat().st_mode) for p in tmp_path.iterdir()}
    assert modes.pop("takeover.sock").startswith("s")
    assert modes == {
        "lock": "-rw-------",
        "takeover": "-rw-------",
        "volumes": "drwxr-xr-x",
        "snapshots": "drwxr-xr-x",
    }


def test_lock_after_a_driver_that_stopped_listening(tmp_path: Path) -> None:
    with socket.socket(socket.AF_UNIX) as gone:
        gone.bind(str(tmp_path / "takeover.sock"))
    os.close(Store(tmp_path).lock())


def test_create_and_virtual_size(st_: Store) -> None:
    st_.create(st_.volume("pvc-1"), 300 * MIB)
    assert store.virtual_size(st_.volume("pvc-1")) == 300 * MIB


def test_virtual_size_refuses_non_qcow2(tmp_path: Path) -> None:
    (tmp_path / "raw").write_bytes(b"\0" * 64)
    (tmp_path / "short").write_bytes(b"QFI\xfb")
    for name in ("raw", "short"):
        with pytest.raises(ValueError, match="not a qcow2 image"):
            store.virtual_size(tmp_path / name)


def test_failed_create_leaves_nothing(
    st_: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*args: str) -> None:
        Path(args[-2]).write_bytes(b"half")
        raise subprocess.CalledProcessError(1, args)

    monkeypatch.setattr(store, "qemu_img", fail)
    with pytest.raises(subprocess.CalledProcessError):
        st_.create(st_.volume("pvc-1"), MIB)
    assert list(st_.volumes.iterdir()) == []


def test_snapshot_records_its_volume_and_clones_grow(st_: Store) -> None:
    st_.create(st_.volume("pvc-1"), 300 * MIB)
    st_.capture(st_.volume("pvc-1"), st_.snapshot("snap-1"), "pvc-1")
    st_.clone(st_.snapshot("snap-1"), st_.volume("pvc-2"), 600 * MIB)
    st_.clone(st_.snapshot("snap-1"), st_.volume("pvc-3"), 300 * MIB)
    assert store.virtual_size(st_.snapshot("snap-1")) == 300 * MIB
    assert st_.source_of(st_.snapshot("snap-1")) == "pvc-1"
    assert store.virtual_size(st_.volume("pvc-2")) == 600 * MIB
    assert store.virtual_size(st_.volume("pvc-3")) == 300 * MIB


def test_qemu_img_runs_the_program(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    store.qemu_img("create", "-q", "-f", "qcow2", str(tmp_path / "v"), str(MIB))
    assert store.virtual_size(tmp_path / "v") == MIB
    with pytest.raises(subprocess.CalledProcessError):
        store.qemu_img("info", str(tmp_path / "missing"))
    assert "No such file" in capfd.readouterr().err  # what went wrong is in the log
