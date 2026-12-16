import os
import re
import stat
import sys
import tempfile
import time
from contextlib import contextmanager
from typing import Any, Iterator

import structlog

from pytest_mes_core.host_adapters.base import HostAdapterError


class _DummyFcntl:
    LOCK_EX: int = 2
    LOCK_NB: int = 4
    LOCK_UN: int = 8

    @staticmethod
    def flock(fd: Any, operation: int) -> None:
        pass
try:
    import fcntl
    HAS_FCNTL = True
except ImportError:
    HAS_FCNTL = False
    fcntl = _DummyFcntl()
logger = structlog.get_logger('mes_core.host_adapters.mutex')

class HostMutexTimeoutError(HostAdapterError):
    """Raised when a pytest-xdist worker fails to acquire a shared hardware resource."""
    pass

@contextmanager
def hardware_mutex(resource_name: str, timeout_s: float=60.0) -> Iterator[None]:
    """Prevents parallel pytest-xdist workers from colliding on physical USB hardware.

    Defensively logs waiting states, prevents deadlocks, and relies on the OS kernel
    for bulletproof lock release even on SIGKILL.

    Args:
        resource_name: The unique string identifier for the hardware resource.
        timeout_s: Maximum time to wait for the lock before aborting.

    Yields:
        None

    Raises:
        HostMutexTimeoutError: If the lock cannot be acquired within the timeout.
    """
    if not HAS_FCNTL:
        logger.warning('fcntl_not_available_on_this_os_hardware_lock_resource_name_bypassed_do_not_run_parallel_tests', resource_name=resource_name)
        yield
        return
    safe_name = re.sub(r'[^A-Za-z0-9._-]', '_', resource_name)
    lock_dir = os.path.join(tempfile.gettempdir(), 'mes_locks')
    lock_file = os.path.join(lock_dir, f'mes_hw_{safe_name}.lock')
    # Every user (operator, sudo pytest, MCP server) must lock the SAME file, so never fall back to a private one.
    # The dir is world-writable, so another local user may plant symlinks/hardlinks here: never follow them,
    # and only chmod what this uid owns (a planted link must not make a victim file world-writable under sudo).
    try:
        os.makedirs(lock_dir, mode=0o777, exist_ok=True)
        dir_st = os.lstat(lock_dir)
        if not stat.S_ISDIR(dir_st.st_mode):
            raise HostAdapterError(f'Hardware lock dir {lock_dir} is not a real directory; refusing to use it.')
        if dir_st.st_uid == os.getuid():
            try:
                os.chmod(lock_dir, 0o1777)  # sticky: other users cannot delete a held lock file
            except OSError:
                pass
        fd = os.open(lock_file, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o666)
    except PermissionError as e:
        err_msg = f'Cannot open shared hardware lock {lock_file} ({e}). Run: chmod 666 {lock_file}'
        logger.critical('fatal_err_msg', err_msg=err_msg)
        raise HostAdapterError(err_msg) from e
    except OSError as e:  # ELOOP: the lock path is a symlink
        err_msg = f'Refusing hardware lock {lock_file}: {e}'
        logger.critical('fatal_err_msg', err_msg=err_msg)
        raise HostAdapterError(err_msg) from e
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        os.close(fd)
        err_msg = f'Refusing hardware lock {lock_file}: not a plain single-link file.'
        logger.critical('fatal_err_msg', err_msg=err_msg)
        raise HostAdapterError(err_msg)
    if st.st_uid == os.getuid():
        try:
            os.fchmod(fd, 0o666)  # the umask strips group/other write at creation
        except OSError:
            pass
    logger.debug('attempting_to_acquire_os_lock_on_lock_file', lock_file=lock_file)
    t0 = time.perf_counter()
    waiting_logged = False
    with os.fdopen(fd, 'r+') as f:
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if not waiting_logged:
                    logger.info('hardware_resource_name_is_currently_busy_worker_queued_timeout_timeout_s_s', resource_name=resource_name, timeout_s=timeout_s)
                    waiting_logged = True
                if time.perf_counter() - t0 > timeout_s:
                    f.seek(0)
                    holder = f.read().strip() or 'unknown process'
                    err_msg = f'Failed to acquire {resource_name} after {timeout_s}s: held by {holder}.'
                    logger.critical('fatal_err_msg', err_msg=err_msg)
                    raise HostMutexTimeoutError(err_msg)
                time.sleep(0.2)
        # Record the holder so a refused caller can tell the user which process to stop.
        f.seek(0)
        f.truncate()
        f.write(f'pid {os.getpid()} ({os.path.basename(sys.argv[0]) or "python"})\n')
        f.flush()
        wait_duration = time.perf_counter() - t0
        if waiting_logged:
            logger.info('worker_successfully_acquired_resource_name_after_waiting_wait_duration_s', resource_name=resource_name, wait_duration=wait_duration)
        else:
            logger.debug('acquired_resource_name_instantly', resource_name=resource_name)
        try:
            yield
        finally:
            logger.debug('zero_leakage_releasing_os_lock_on_resource_name', resource_name=resource_name)
            fcntl.flock(f, fcntl.LOCK_UN)
