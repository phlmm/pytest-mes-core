import asyncio
import os
import re
import signal
import sys
import tempfile
from typing import Any, Optional

from pytest_mes_core.utils.operator_prompt import PROMPT_DIR_ENV


class MesTestController:
    """Agnostic controller managing the pytest subprocess and telemetry queues."""

    _instance: Optional['MesTestController'] = None
    process: Optional[asyncio.subprocess.Process]
    is_running: bool
    prompt_dir: Optional[str]
    log_subscribers: list[asyncio.Queue[str]]
    _stdout_task: Optional[asyncio.Task[Any]]
    _wait_task: Optional[asyncio.Task[Any]]
    _lock: Optional[asyncio.Lock]
    _lock_loop: Optional[asyncio.AbstractEventLoop]

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super(MesTestController, cls).__new__(cls)
            cls._instance.process = None
            cls._instance.is_running = False
            cls._instance.prompt_dir = None
            cls._instance.log_subscribers = []
            cls._instance._stdout_task = None
            cls._instance._wait_task = None
            cls._instance._lock = None
            cls._instance._lock_loop = None
        return cls._instance

    def __init__(self):
        # State initialized in __new__ to enforce Singleton
        pass

    def _get_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._lock is None or self._lock_loop is not loop:
            self._lock = asyncio.Lock()
            self._lock_loop = loop
        return self._lock

    async def start_test(
        self,
        project_path: str,
        operator_id: str,
        env_config: Optional[str] = None,
        extra_args: Optional[list[str]] = None,
        extra_env: Optional[dict[str, str]] = None,
    ):
        async with self._get_lock():
            if self.is_running:
                raise RuntimeError("A test is already running.")
            # These come from the HTTP API: a leading '-' would be parsed as a pytest option (e.g. --basetemp deletes a dir).
            for name, value in (("project_path", project_path), ("operator_id", operator_id), ("env_config", env_config or "")):
                if value.startswith("-") or "\0" in value:
                    raise RuntimeError(f"Invalid {name}: {value!r}")

            cmd = [sys.executable, "-m", "pytest", project_path, "-p", "mes_core", f"--operator-id={operator_id}"]
            if env_config:
                cmd.append(f"--env-config={env_config}")
            if extra_args:
                cmd.extend(extra_args)

            sub_env = os.environ.copy()
            if extra_env:
                sub_env.update(extra_env)
            # Operator questions from tests (e.g. LED visual checks) are answered through files in this dir.
            self.prompt_dir = tempfile.mkdtemp(prefix="mes_prompt_")
            sub_env[PROMPT_DIR_ENV] = self.prompt_dir

            try:
                self.process = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                    env=sub_env,
                    start_new_session=True,
                )
                self.is_running = True

                self._stdout_task = asyncio.create_task(self._read_stdout())
                self._wait_task = asyncio.create_task(self._wait_for_process())

                return self.process.pid
            except Exception as e:
                self.is_running = False
                self.process = None
                raise RuntimeError(f"Failed to start test: {e}")

    async def stop_test(self):
        if not self.is_running or not self.process:
            return False

        try:
            try:
                os.killpg(self.process.pid, signal.SIGTERM)
            except (ProcessLookupError, OSError):
                os.kill(self.process.pid, signal.SIGTERM)
            return True
        except ProcessLookupError:
            self.is_running = False
            self.process = None
            return False

    def subscribe_telemetry(self) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=1000)
        self.log_subscribers.append(queue)
        return queue

    def unsubscribe_telemetry(self, queue: asyncio.Queue):
        if queue in self.log_subscribers:
            self.log_subscribers.remove(queue)

    async def _read_stdout(self):
        proc = self.process
        if not proc or not proc.stdout:
            return

        pending = b''
        while True:
            # Fixed-size reads: readline() raises on lines > 64 KiB ('\r'-only progress bars from uuu/bmaptool),
            # which killed this task and left the child blocked on a full pipe.
            chunk = await proc.stdout.read(4096)
            if not chunk:
                break
            *lines, pending = re.split(rb'\r\n|\r|\n', pending + chunk)
            if len(pending) > 65536:
                lines.append(pending)
                pending = b''
            for line in lines:
                self._publish(line)
        if pending:
            self._publish(pending)

    def _publish(self, line: bytes) -> None:
        line_str = line.decode('utf-8', errors='replace').rstrip()
        if not line_str:
            return
        for queue in list(self.log_subscribers):
            try:
                queue.put_nowait(line_str)
            except asyncio.QueueFull:
                try:
                    queue.get_nowait()
                    queue.put_nowait(line_str)
                except Exception:
                    pass

    async def _wait_for_process(self):
        proc = self.process
        if not proc:
            return
        try:
            await proc.wait()
            if self._stdout_task:
                await self._stdout_task
                self._stdout_task = None
        finally:
            self.is_running = False
            self.process = None
            self._wait_task = None
