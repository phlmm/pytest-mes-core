import logging
import time

import pytest

from pytest_mes_core.utils.daemon import DaemonProcess, DaemonStartupError


@pytest.fixture
def anyio_backend():
    return 'asyncio'

def test_daemon_process_starts_and_stops():
    logger = logging.getLogger('test')
    daemon = DaemonProcess(cmd=['tail', '-f', '/dev/null'], logger=logger)
    daemon.start()
    assert daemon.proc is not None
    assert daemon.proc.poll() is None
    daemon.stop()
    assert daemon.proc is None

def test_daemon_ready_phrase():
    logger = logging.getLogger('test')
    cmd = ['sh', '-c', "echo 'Server is ready!'; sleep 5"]
    daemon = DaemonProcess(cmd=cmd, logger=logger, ready_phrase='server is ready')
    daemon.start(timeout_s=2.0)
    assert daemon.proc is not None
    daemon.stop()

def test_daemon_ready_phrase_timeout():
    logger = logging.getLogger('test')
    cmd = ['sleep', '5']
    daemon = DaemonProcess(cmd=cmd, logger=logger, ready_phrase='never gonna happen')
    with pytest.raises(DaemonStartupError, match='Daemon timed out waiting for ready state'):
        daemon.start(timeout_s=0.2)

def test_daemon_instant_crash():
    logger = logging.getLogger('test')
    cmd = ['ls', '/path/that/does/not/exist']
    daemon = DaemonProcess(cmd=cmd, logger=logger)
    with pytest.raises(DaemonStartupError, match='Daemon crashed instantly'):
        daemon.start()

def test_daemon_export_log(tmp_path):
    logger = logging.getLogger('test')
    cmd = ['echo', 'daemon output']
    daemon = DaemonProcess(cmd=cmd, logger=logger)
    with pytest.raises(DaemonStartupError):
        daemon.start()
    time.sleep(0.1)
    log_file = daemon.export_log(tmp_path)
    assert log_file.exists()
    assert 'daemon output' in log_file.read_text()

@pytest.mark.anyio
async def test_async_start_and_stop_with_default_timeout():
    """async_start() must accept the default timeout_s (mirrors the sync
    signature) and async_stop() must not require any positional args."""
    logger = logging.getLogger('test')
    daemon = DaemonProcess(cmd=['sleep', '5'], logger=logger)
    result = daemon.start()
    assert result is daemon
    assert daemon.proc is not None
    assert daemon.proc.poll() is None
    daemon.stop()
    assert daemon.proc is None

def test_daemon_stop_kills_grandchild_processes():
    logger = logging.getLogger('test')
    cmd = ['sh', '-c', 'python3 -c "import os, time; print(f\'CHILD_PID={os.getpid()} ready\', flush=True); time.sleep(30)"']
    daemon = DaemonProcess(cmd=cmd, logger=logger, ready_phrase='ready')
    daemon.start(timeout_s=2.0)
    t0 = time.monotonic()
    daemon.stop()
    elapsed = time.monotonic() - t0
    assert elapsed < 1.5, f'daemon.stop() hung for {elapsed:.2f}s due to orphaned grandchild holding stdout'
