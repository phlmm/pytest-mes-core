import codecs
import logging
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import List, Optional, Union


class ProcessExecutionError(Exception):
    pass

class ProcessTimeoutError(ProcessExecutionError):
    pass


def _kill_tree(proc: 'subprocess.Popen[bytes]') -> None:
    """Kills the child's whole session: wrapper scripts (e.g. ipecmd.sh) leave the real tool (JVM) as a grandchild."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        proc.kill()
    proc.wait()

class LiveProcess:
    """
    Stateful object representing an OS-level subprocess.
    Handles live terminal streaming, telemetry capture, and artifact exporting.
    """

    def __init__(
        self,
        cmd: List[str],
        timeout_s: float,
        logger: logging.Logger,
        cwd: Optional[Union[Path, str]] = None
    ):
        self.cmd = cmd
        self.cmd_str = ' '.join(cmd)
        self.timeout_s = timeout_s
        self.logger = logger
        self.cwd = Path(cwd) if cwd is not None else None
        self.stdout: str = ''
        self.returncode: Optional[int] = None
        self.duration_s: float = 0.0
        self.executed: bool = False

    def execute(self) -> 'LiveProcess':
        """Runs the process, streams to console, and captures telemetry.

        Returns:
            LiveProcess: The current instance containing telemetry and status.

        Raises:
            RuntimeError: If the process has already been executed.
            ProcessTimeoutError: If the command times out.
            ProcessExecutionError: If the process execution fails unexpectedly.
        """
        if self.executed:
            raise RuntimeError(f"Process '{self.cmd[0]}' has already been executed.")
        if self.cwd:
            self.logger.debug(f'[OS] Executing in {self.cwd}: {self.cmd_str}')
        else:
            self.logger.debug(f'[OS] Executing: {self.cmd_str}')
        t0 = time.perf_counter()
        proc: Optional[subprocess.Popen[bytes]] = None
        _stdout_chunks: list[str] = []
        decoder = codecs.getincrementaldecoder('utf-8')(errors='replace')

        def _drain_fd(fd: int) -> bool:
            """Read all currently available bytes from *fd*. Returns True if EOF reached."""
            while True:
                try:
                    raw = os.read(fd, 4096)
                except BlockingIOError:
                    return False
                if not raw:
                    return True
                text = decoder.decode(raw, final=False)
                if text:
                    sys.stdout.write(text)
                    sys.stdout.flush()
                    _stdout_chunks.append(text)

        try:
            proc = subprocess.Popen(
                self.cmd,
                cwd=str(self.cwd) if self.cwd else None,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=False,
                bufsize=0,
                start_new_session=True,
            )
            assert proc.stdout is not None
            fd = proc.stdout.fileno()
            os.set_blocking(fd, False)
            while True:
                if time.perf_counter() - t0 > self.timeout_s:
                    raise subprocess.TimeoutExpired(self.cmd, self.timeout_s)
                eof = _drain_fd(fd)
                if proc.poll() is not None:
                    if not eof:
                        _drain_fd(fd)
                    break
                time.sleep(0.005)
            tail = decoder.decode(b'', final=True)
            if tail:
                sys.stdout.write(tail)
                sys.stdout.flush()
                _stdout_chunks.append(tail)
            proc.wait(timeout=self.timeout_s)
            self.returncode = proc.returncode
        except subprocess.TimeoutExpired:
            self.logger.critical(f'\n[OS] FATAL: Process hung for >{self.timeout_s}s! Executing hard kill.')
            if proc is not None:
                _kill_tree(proc)
            self.returncode = -1
            raise ProcessTimeoutError(f'Command timed out: {self.cmd_str}')
        except KeyboardInterrupt:
            if proc is not None:
                _kill_tree(proc)
            self.returncode = -1
            raise
        except Exception as e:
            self.logger.critical(f'\n[OS] FATAL: Subprocess failure: {e}')
            self.returncode = -2
            raise ProcessExecutionError(f'Process execution failed: {e}')
        finally:
            if proc is not None:
                if proc.poll() is None:
                    _kill_tree(proc)
                if proc.stdout is not None:
                    try:
                        proc.stdout.close()
                    except Exception:
                        pass
            self.stdout = ''.join(_stdout_chunks)
            self.duration_s = round(time.perf_counter() - t0, 3)
            self.executed = True
        return self


    def export_log(self, export_dir: Path) -> Path:
        """Dumps the raw unedited output to a discrete text file for CI/CD artifacts.

        Args:
            export_dir: Directory where the log file should be saved.

        Returns:
            Path: The full path to the exported log file.

        Raises:
            RuntimeError: If called before the process has been executed.
        """
        if not self.executed:
            raise RuntimeError("Cannot export a process that hasn't run.")
        export_dir.mkdir(parents=True, exist_ok=True)
        filename = f'{Path(self.cmd[0]).name}_{int(time.time())}.log'
        filepath = export_dir / filename
        with open(filepath, 'w') as f:
            f.write(f'COMMAND: {self.cmd_str}\n')
            if self.cwd:
                f.write(f'CWD: {self.cwd}\n')
            f.write(f'EXIT CODE: {self.returncode}\n')
            f.write(f'DURATION: {self.duration_s}s\n')
            f.write('-' * 40 + '\n')
            f.write(self.stdout)
        self.logger.debug(f'[OS] Process trace exported to {filepath}')
        return filepath


    def to_dict(self) -> dict:
        """Serializes the telemetry for injection into Pytest JSON reports.

        Returns:
            dict: Telemetry data containing cmd, returncode, duration, and output size.
        """
        data = {
            'cmd': self.cmd_str,
            'returncode': self.returncode,
            'duration_s': self.duration_s,
            'output_length_bytes': len(self.stdout)
        }
        if self.cwd:
            data['cwd'] = str(self.cwd)
        return data
