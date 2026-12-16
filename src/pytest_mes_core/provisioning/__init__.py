# src/pytest_mes_core/provisioning/__init__.py

"""
MES Core Provisioning Layer
---------------------------
Manages the physical and cryptographic injection of firmware,
operating systems, and security credentials onto bare silicon.
Enforces strict validation, host-safety, and hardware isolation.
"""

# Contracts & Exceptions
from .base import BaseProvisioner, ImageVerificationError, ProvisioningError, SiliconLockError
from .block_device import BmapBlockDeviceProvisioner

# Bootstrapping & Hardware State
from .bootstrap import HardwareBootstrapper

# Flashing Tools
from .jtag import OpenOcdRpcProvisioner
from .mcu_flasher import McuProvisioner
from .microchip import MicrochipIpeProvisioner
from .pk2cmd import Pk2cmdProvisioner

# Cryptography
from .pki import PkiPairingValidator, PkiProvisioner

# Network Asset Fetching
from .secure_fetch import SecureAssetFetcher, SecureFetchError
from .tezi_uuu import UuuTeziProvisioner

__all__ = [
    # Contracts & Exceptions
    "BaseProvisioner",
    "ProvisioningError",
    "ImageVerificationError",
    "SiliconLockError",
    "SecureFetchError",

    # Bootstrapping
    "HardwareBootstrapper",

    # Network Assets
    "SecureAssetFetcher",

    # Flashing Tools
    "OpenOcdRpcProvisioner",
    "MicrochipIpeProvisioner",
    "Pk2cmdProvisioner",
    "UuuTeziProvisioner",
    "BmapBlockDeviceProvisioner",
    "McuProvisioner",

    # Cryptography
    "PkiProvisioner",
    "PkiPairingValidator"
]
