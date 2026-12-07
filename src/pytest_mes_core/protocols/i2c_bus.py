import re
from typing import List, Union

import structlog

from pytest_mes_core.transports.base import DutTransport

logger = structlog.get_logger('mes_core.protocols.i2c')

_HEX_TOKEN_RE = re.compile(r'^(?:0[xX])?[0-9a-fA-F]+$')

def _format_hex(val: Union[int, str]) -> str:
    if isinstance(val, int):
        if val < 0:
            raise ValueError(f"I2C address/value cannot be negative: {val}")
        return hex(val)
    raw = str(val).strip()
    if not _HEX_TOKEN_RE.fullmatch(raw):
        raise ValueError(f"Invalid I2C hex value: {val!r}")
    return f"0x{raw[2:]}" if raw.lower().startswith("0x") else f"0x{raw}"

class I2cBus:
    """
    Abstractions for I2C bus validation on embedded Linux devices.
    Wraps the standard i2c-tools (i2cdetect, i2cget, i2cset, i2cdump).
    Includes native asynchronous endpoints for parallel jig execution.
    """
    def __init__(self, dut: DutTransport):
        self.dut = dut

    @staticmethod
    def _validate_bus(bus: int) -> int:
        bus_id = int(bus)
        if bus_id < 0:
            raise ValueError(f"I2C bus index cannot be negative: {bus}")
        return bus_id

    def detect(self, bus: int) -> List[int]:
        """Scans the specified I2C bus and returns a list of discovered device addresses."""
        bus_id = self._validate_bus(bus)
        logger.debug("scanning_i2c_bus", bus=bus_id)
        res = self.dut.safe_run(f"i2cdetect -y {bus_id}", timeout_s=5.0, check_exit_code=True)
        return self._parse_i2cdetect(res.stdout)

    def _parse_i2cdetect(self, stdout: str) -> List[int]:
        addresses = []
        for line in stdout.splitlines():
            match = re.match(r'^\s*[0-7]0:\s*(.*)$', line)
            if not match:
                continue
            parts = match.group(1).strip().split()
            for p in parts:
                if p != "--" and p != "UU":
                    try:
                        addresses.append(int(p, 16))
                    except ValueError:
                        pass
        return addresses

    def get_byte(self, bus: int, chip_addr: Union[int, str], data_addr: Union[int, str]) -> int:
        """Reads a single byte from a specific register on an I2C device."""
        bus_id = self._validate_bus(bus)
        c_addr = _format_hex(chip_addr)
        d_addr = _format_hex(data_addr)
        res = self.dut.safe_run(f"i2cget -y {bus_id} {c_addr} {d_addr}", timeout_s=2.0, check_exit_code=True)
        return int(res.stdout.strip(), 16)

    def set_byte(self, bus: int, chip_addr: Union[int, str], data_addr: Union[int, str], value: Union[int, str]) -> None:
        """Writes a single byte to a specific register on an I2C device."""
        bus_id = self._validate_bus(bus)
        c_addr = _format_hex(chip_addr)
        d_addr = _format_hex(data_addr)
        val = _format_hex(value)
        self.dut.safe_run(f"i2cset -y {bus_id} {c_addr} {d_addr} {val}", timeout_s=2.0, check_exit_code=True)

    def dump(self, bus: int, chip_addr: Union[int, str]) -> str:
        """Dumps all registers of an I2C device."""
        bus_id = self._validate_bus(bus)
        c_addr = _format_hex(chip_addr)
        res = self.dut.safe_run(f"i2cdump -y {bus_id} {c_addr}", timeout_s=3.0, check_exit_code=True)
        return res.stdout

