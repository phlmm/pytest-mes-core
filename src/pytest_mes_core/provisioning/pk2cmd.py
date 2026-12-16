import shutil
import time
from pathlib import Path
from typing import List, Optional

import structlog

from pytest_mes_core.host_adapters.microchip import HostPickitAdapter
from pytest_mes_core.provisioning.base import (
    BaseProvisioner,
    ImageVerificationError,
    ProvisioningError,
)
from pytest_mes_core.utils.process import LiveProcess, ProcessExecutionError, ProcessTimeoutError

logger = structlog.get_logger('mes_core.provisioning.pk2cmd')

# pk2cmd exit codes (cmd_app.h of the PKM/PICkitminus fork).
PK2CMD_PGMVFY_ERROR = 34
# Wrong probe firmware, device file, arguments or hex: a retry cannot fix these.
PK2CMD_FATAL_EXIT_CODES = {11, 24, 36, 37}
PK2CMD_EXIT_REASONS = {
    5: 'Vdd/Vpp voltage error. Check target power and ICSP wiring, or set -A<volts> in extra_flags.',
    7: 'Operation failed.',
    10: 'PICkit not found. Check USB, udev rules and tool_serial (pk2cmd -S lists unit IDs).',
    11: 'PICkit is not running the PKM scripting OS (still in MPLAB mode?). Flash PK3OSV*.hex with the PKM GUI.',
    24: 'PK2DeviceFile.dat not found or failed to load.',
    36: 'pk2cmd rejected a command-line argument.',
    37: 'Firmware hex could not be opened or parsed.',
    39: 'Auto-detect found no part.',
}


class _Pk2cmdFatalError(ProvisioningError):
    """pk2cmd failure that a retry cannot fix."""


def pk2cmd_part_name(device: str) -> str:
    """Maps an IPECMD-style part ('18F57Q43', '33EP512MU810') to the pk2cmd name ('PIC18F57Q43', 'dsPIC33EP512MU810')."""
    if device.upper().startswith(('PIC', 'DSPIC')):
        return device
    if device.startswith(('30', '33')):
        return f'dsPIC{device}'
    return f'PIC{device}'


class Pk2cmdProvisioner(BaseProvisioner):
    """
    Flashes PIC targets with pk2cmd (PKM/PICkitminus fork) over a PICkit 2/3 running the scripting OS.
    Covers parts that MPLAB IPECMD no longer supports on PICkit 3 (e.g. PIC18F-Q43).
    """

    def __init__(
        self,
        pickit_adapter: HostPickitAdapter,
        pk2cmd_path: str,
        device: str,
        timeout_s: int = 60,
        extra_flags: Optional[List[str]] = None,
        retries: int = 1,
    ):
        self.pickit = pickit_adapter
        self.pk2cmd_path = pk2cmd_path
        self.device = pk2cmd_part_name(device)
        self.timeout_s = timeout_s
        self.extra_flags = extra_flags or []
        self.retries = retries

    def _resolve_executable(self) -> Path:
        found = shutil.which(self.pk2cmd_path)
        if found is None:
            err_msg = f'pk2cmd executable not found at {self.pk2cmd_path}.'
            logger.critical('fatal_err_msg', err_msg=err_msg)
            raise ProvisioningError(err_msg)
        return Path(found).resolve()

    def _base_cmd(self, exe: Path) -> List[str]:
        cmd = [str(exe)]
        # A self-built pk2cmd keeps PK2DeviceFile.dat beside the binary; otherwise pk2cmd searches PATH.
        if (exe.parent / 'PK2DeviceFile.dat').is_file():
            cmd.append(f'-B{exe.parent}')
        serial = (self.pickit.tool_serial or '').strip()
        if serial and serial != 'auto':
            cmd.append(f'-S{serial}')
        cmd.append(f'-P{self.device}')
        return cmd

    def _run(self, cmd: List[str]) -> LiveProcess:
        try:
            process = LiveProcess(cmd, self.timeout_s, logger).execute()
        except ProcessTimeoutError:
            raise ProvisioningError(f'pk2cmd timed out after {self.timeout_s}s.')
        except ProcessExecutionError as e:
            err_msg = f'Failed to execute pk2cmd. Error: {e}'
            logger.critical('icsp_fatal_err_msg', err_msg=err_msg)
            raise ProvisioningError(err_msg)
        if process.returncode not in (0, None):
            self._export_log(process)
            reason = PK2CMD_EXIT_REASONS.get(process.returncode or 0, 'Unknown error.')
            if process.returncode == PK2CMD_PGMVFY_ERROR:
                logger.critical('icsp_fatal_pk2cmd_readback_mismatch', device=self.device)
                raise ImageVerificationError(f'pk2cmd program/verify readback failed on {self.device}.')
            logger.critical('icsp_fatal_pk2cmd_nonzero_exit', returncode=process.returncode, reason=reason)
            if process.returncode in PK2CMD_FATAL_EXIT_CODES:
                raise _Pk2cmdFatalError(f'pk2cmd exit code {process.returncode}: {reason}')
            raise ProvisioningError(f'pk2cmd exit code {process.returncode}: {reason}')
        return process

    @staticmethod
    def _export_log(process: LiveProcess) -> None:
        try:
            log_path = process.export_log(Path('/tmp/mes_artifacts'))
            logger.info('icsp_pk2cmd_trace_saved', log_path=log_path)
        except OSError as e:
            logger.warning('icsp_export_log_failed', error=str(e))

    def _check_target(self, exe: Path) -> None:
        """Reads the Device ID first so a wrong or missing chip is never programmed with the configured part's scripts."""
        process = self._run(self._base_cmd(exe) + ['-I'] + self.extra_flags)
        out = process.stdout.lower()
        if '<no device>' in out or 'device id = 0000' in out:
            self._export_log(process)
            raise ProvisioningError(f"Target silicon '{self.device}' not detected. Check ICSP wiring and VDD.")
        if 'device mismatch' in out:
            self._export_log(process)
            raise ProvisioningError(f"Target silicon does not match configured device '{self.device}'.")

    def _flash_once(self, exe: Path, image_path: Path) -> bool:
        self._check_target(exe)
        # -M erases and programs all regions, -Y reads back, -R releases /MCLR so the firmware runs.
        cmd = self._base_cmd(exe) + [f'-F{image_path.resolve()}', '-M', '-Y', '-R'] + self.extra_flags
        process = self._run(cmd)
        out = process.stdout.lower()
        if 'program succeeded' not in out or 'verify succeeded' not in out:
            self._export_log(process)
            raise ProvisioningError('pk2cmd exited 0 but did not confirm program and verify succeeded.')
        logger.info('icsp_pk2cmd_flashed_and_verified', device=self.device, duration_s=process.duration_s)
        return True

    def provision(self, image_path: Path) -> bool:
        """Erases, programs, verifies and releases the target with pk2cmd.

        Raises:
            ProvisioningError: Missing executable/hex, probe or target not found, wrong probe firmware.
            ImageVerificationError: Readback does not match the hex.
        """
        exe = self._resolve_executable()
        if not image_path.exists():
            err_msg = f'Firmware hex not found: {image_path}'
            logger.critical('fatal_err_msg', err_msg=err_msg)
            raise ProvisioningError(err_msg)
        logger.info('initiating_pk2cmd_flash', device=self.device, name=image_path.name)

        total_attempts = 1 + max(0, self.retries)
        for attempt in range(1, total_attempts + 1):
            try:
                return self._flash_once(exe, image_path)
            except _Pk2cmdFatalError:
                raise
            except ProvisioningError as e:
                if attempt >= total_attempts:
                    raise
                logger.warning('icsp_flash_attempt_failed_retrying', attempt=attempt,
                               total_attempts=total_attempts, error=str(e), backoff_s=2.0)
                time.sleep(2.0)
        raise ProvisioningError('pk2cmd flash retries exhausted.')
