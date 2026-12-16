"""
MES Core Protocols Layer
------------------------
Hardware physics evaluation, telemetry generation, and physical fault isolation.
All protocols strictly return the immutable ValidatorResult contract.
"""

# 1. Core Contracts (The Currency)
from .base import ValidatorResult
from .block_storage import BlockDeviceValidator
from .can_bus import CanTopologyValidator, read_can_health
from .efuse import NvmemEfuseValidator

# 2. System & Environment
from .environment import EnvironmentValidator

# 3. Networking & Communications
from .ethernet import EthernetValidator
from .executable import CustomPayloadValidator

# 5. Physical I/O
from .gpio import GpioEdgeValidator, GpioLedActuator, GpioLoopbackValidator
from .iio_data import IioAdcValidator, IioDacActuator

# 4. Silicon & Memory
from .memory import NativeMemoryValidator
from .mmio import MmioValidator
from .sysfs_poller import BackgroundSysfsPoller
from .time_sync import RtcTimeValidator
from .uart_loopback import UartTopologyValidator

# 6. USB
from .usb import UsbMassStorageValidator

# ==========================================
# STRICT PUBLIC API BOUNDARY
# ==========================================
__all__ = [
    # Contracts
    "ValidatorResult",

    # System & Environment
    "EnvironmentValidator",
    "RtcTimeValidator",
    "BackgroundSysfsPoller",
    "CustomPayloadValidator",

    # Networking & Communications
    "EthernetValidator",
    "CanTopologyValidator",
    "read_can_health",
    "UartTopologyValidator",

    # Silicon & Memory
    "NativeMemoryValidator",
    "BlockDeviceValidator",
    "NvmemEfuseValidator",
    "MmioValidator",

    # Physical I/O
    "GpioEdgeValidator",
    "GpioLedActuator",
    "GpioLoopbackValidator",
    "IioAdcValidator",
    "IioDacActuator",

    # USB
    "UsbMassStorageValidator"
]
