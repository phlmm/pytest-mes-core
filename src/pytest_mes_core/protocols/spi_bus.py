import shlex
from typing import List

import structlog

from pytest_mes_core.transports.base import DutTransport

logger = structlog.get_logger('mes_core.protocols.spi')

class SpiBus:
    """Abstractions for SPI bus validation using spi-tools (spi-config, spi-pipe)."""
    def __init__(self, dut: DutTransport):
        self.dut = dut

    def config(self, device: str, mode: int = 0, bits: int = 8, speed_hz: int = 1000000) -> None:
        """Configures the SPI device using spi-config."""
        logger.debug("configuring_spi", device=device, mode=mode, bits=bits, speed_hz=speed_hz)
        cmd = f"spi-config -d {shlex.quote(device)} -m {int(mode)} -b {int(bits)} -s {int(speed_hz)}"
        self.dut.safe_run(cmd, timeout_s=2.0, check_exit_code=True)


    def transfer(self, device: str, tx_hex_bytes: List[str]) -> List[str]:
        """Transfers data over SPI using spi-pipe and returns received hex byte strings."""
        if not tx_hex_bytes:
            return []

        hex_str = ""
        for raw_byte in tx_hex_bytes:
            byte_val = int(str(raw_byte).strip(), 16)
            if not 0 <= byte_val <= 255:
                raise ValueError(f"SPI byte value out of range [0, 255]: {raw_byte!r}")
            hex_str += f"\\x{byte_val:02x}"
        cmd = f"printf '{hex_str}' | spi-pipe -d {shlex.quote(device)} | od -An -v -t x1"
        res = self.dut.safe_run(cmd, timeout_s=3.0, check_exit_code=True)

        return self._parse_od_output(res.stdout)


    def _parse_od_output(self, stdout: str) -> List[str]:
        rx_bytes = []
        for line in stdout.splitlines():
            parts = line.strip().split()
            for p in parts:
                rx_bytes.append(p.zfill(2).upper())
        return rx_bytes
