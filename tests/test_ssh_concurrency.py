"""Concurrency regression test for EphemeralSSHClient connection lifecycle."""
from __future__ import annotations

import threading
import time
from types import SimpleNamespace

from paramiko.ssh_exception import SSHException

from pytest_mes_core.config import SshTargetConfig
from pytest_mes_core.transports.ssh import EphemeralSSHClient


def test_concurrent_connect_serializes_fabric_client_open() -> None:
    cfg = SshTargetConfig(ip_address="192.168.11.1", user="root", port=22, connect_timeout_s=1.0)
    ssh = EphemeralSSHClient(cfg)

    entered_open = threading.Event()
    race_errors: list[BaseException] = []
    caller_errors: list[BaseException] = []
    state_lock = threading.Lock()

    class FakeParamikoClient:
        def __init__(self) -> None:
            self._transport = None

        def get_host_keys(self) -> dict[str, object]:
            return {}

        def close(self) -> None:
            self._transport = None

    class FakeFabricConnection:
        def __init__(self) -> None:
            self.client = FakeParamikoClient()
            self.transport = None
            self.open_calls = 0
            self._opening = False

        @property
        def is_connected(self) -> bool:
            return self.transport is not None

        def open(self) -> None:
            with state_lock:
                self.open_calls += 1
                if self._opening:
                    raise SSHException("No existing session")
                self._opening = True
            try:
                self.client._transport = SimpleNamespace(_log=lambda *a: None)
                entered_open.set()
                time.sleep(0.05)
                try:
                    self.client._transport._log("connected")
                except Exception as exc:
                    race_errors.append(exc)
                    raise
                self.transport = self.client._transport
            finally:
                with state_lock:
                    self._opening = False

        def close(self) -> None:
            self.transport = None
            self.client.close()

    fake_conn = FakeFabricConnection()
    ssh.conn = fake_conn  # type: ignore[assignment]

    def worker_first() -> None:
        try:
            ssh.connect()
        except BaseException as exc:
            caller_errors.append(exc)

    def worker_second() -> None:
        assert entered_open.wait(timeout=2.0)
        try:
            ssh.connect()
        except BaseException as exc:
            caller_errors.append(exc)

    t1 = threading.Thread(target=worker_first)
    t2 = threading.Thread(target=worker_second)
    t1.start()
    t2.start()
    t1.join(timeout=30.0)
    t2.join(timeout=30.0)

    assert not t1.is_alive()
    assert not t2.is_alive()
    assert race_errors == []
    assert caller_errors == []
    assert ssh.is_connected is True
    assert fake_conn.open_calls == 1


def test_hung_command_does_not_block_is_connected_or_disconnect() -> None:
    """Panic failover calls is_connected/disconnect() from the watchdog while safe_run() is stuck in conn.run()."""
    cfg = SshTargetConfig(ip_address="192.168.11.1", user="root", port=22, connect_timeout_s=1.0)
    ssh = EphemeralSSHClient(cfg)
    running = threading.Event()
    release = threading.Event()

    class HungConnection:
        is_connected = True
        client = None
        transport = None

        def run(self, *args: object, **kwargs: object) -> None:
            running.set()
            release.wait(timeout=5.0)
            raise EOFError("socket closed under us")

        def close(self) -> None:
            self.is_connected = False
            release.set()

    ssh.conn = HungConnection()  # type: ignore[assignment]
    errors: list[BaseException] = []

    def run_cmd() -> None:
        try:
            ssh.safe_run("sleep 30")
        except BaseException as exc:
            errors.append(exc)

    worker = threading.Thread(target=run_cmd)
    worker.start()
    assert running.wait(timeout=2.0)

    t0 = time.perf_counter()
    assert ssh.is_connected is True
    ssh.disconnect()
    elapsed = time.perf_counter() - t0
    worker.join(timeout=5.0)

    assert elapsed < 0.5
    assert not worker.is_alive()
    assert errors and "severed" in str(errors[0])
