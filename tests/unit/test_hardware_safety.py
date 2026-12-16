import logging
import os
import stat
import tempfile
import time

import pytest

from pytest_mes_core.host_adapters.base import HostAdapterError
from pytest_mes_core.host_adapters.mutex import hardware_mutex
from pytest_mes_core.utils.process import LiveProcess, ProcessTimeoutError


def test_live_process_timeout_kills_grandchild():
    # Mimics ipecmd.sh: a wrapper shell whose real worker (the JVM) is a grandchild.
    proc = LiveProcess(["sh", "-c", "sleep 60 & echo $!; wait"], timeout_s=1.0, logger=logging.getLogger("t"))
    with pytest.raises(ProcessTimeoutError):
        proc.execute()
    grandchild = int(proc.stdout.split()[0])
    deadline = time.monotonic() + 3.0
    while _alive(grandchild) and time.monotonic() < deadline:
        time.sleep(0.05)  # SIGKILLed orphan is reaped by its new parent shortly after
    assert not _alive(grandchild)


def _alive(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().split()[2] != "Z"
    except FileNotFoundError:
        return False


@pytest.fixture
def lock_tmp(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    return tmp_path / "mes_locks"


def test_mutex_lock_file_is_shared_across_users(lock_tmp):
    with hardware_mutex("sdmux_TEST01", timeout_s=1.0):
        pass
    assert stat.S_IMODE((lock_tmp / "mes_hw_sdmux_TEST01.lock").stat().st_mode) == 0o666
    assert lock_tmp.stat().st_mode & stat.S_ISVTX


@pytest.mark.usefixtures("lock_tmp")
def test_mutex_permission_error_is_fatal_not_private_fallback(monkeypatch):
    def deny(*_args, **_kwargs):
        raise PermissionError("denied")
    monkeypatch.setattr("pytest_mes_core.host_adapters.mutex.os.open", deny)
    with pytest.raises(HostAdapterError, match="chmod 666"):
        with hardware_mutex("pickit_TEST02", timeout_s=1.0):
            pass


def test_mutex_refuses_planted_symlink(lock_tmp, tmp_path):
    victim = tmp_path / "victim.txt"
    victim.write_text("secret")
    victim.chmod(0o600)
    lock_tmp.mkdir()
    (lock_tmp / "mes_hw_pickit_EVIL.lock").symlink_to(victim)
    with pytest.raises(HostAdapterError, match="Refusing"):
        with hardware_mutex("pickit_EVIL", timeout_s=1.0):
            pass
    assert stat.S_IMODE(victim.stat().st_mode) == 0o600


def test_mutex_refuses_planted_hardlink(lock_tmp, tmp_path):
    victim = tmp_path / "victim.txt"
    victim.write_text("secret")
    victim.chmod(0o600)
    lock_tmp.mkdir()
    os.link(victim, lock_tmp / "mes_hw_pickit_HARD.lock")
    with pytest.raises(HostAdapterError, match="single-link"):
        with hardware_mutex("pickit_HARD", timeout_s=1.0):
            pass
    assert stat.S_IMODE(victim.stat().st_mode) == 0o600
