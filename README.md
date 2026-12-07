# Pytest MES Core (`pytest-mes-core`)

`pytest-mes-core` (`v0.3.1`, Python >= 3.11) is a synchronous Hardware-in-the-Loop (HIL) and Manufacturing Execution System (MES) test framework built as the `mes_core` pytest plugin.

## 1. Architecture and Core Features

The framework enforces a strict Host vs. Target boundary. Python tests, state machines, power supplies, and host adapters run on the Host PC. The Device Under Test (DUT) runs standard POSIX shell commands or bare-metal firmware targets.

- **Schema Validation**: Pydantic v2 enforces `station_env.toml` via `StationEnvironment` (`extra="forbid"`). Pytest stops before power-on if configuration fields are invalid or missing.
- **Physical State Machines**: `EmbeddedLinuxStateMachine` transitions targets across `POWER_OFF`, `ENERGIZED`, `BOOTLOADER`, `OS_USERLAND`, `RECOVERY`, and `DIRTY`. `BareMetalStateMachine` manages MCU debug probes.
- **Failover Transport**: `FailoverTransport` routes commands over SSH (`EphemeralSSHClient`) in `OS_USERLAND` and falls back to UART (`EphemeralSerialClient`) if SSH drops or fails over.
- **Auto-Healing Retries**: `@pytest.mark.hardware_retry(retries=2)` marks a failed target as `DIRTY`, forces a cold power cycle, and retries the test.
- **Composite Telemetry**: Test runs emit JSONL streams, TXT operator receipts, Markdown bring-up reports, HTML certificates, and failure forensic captures (`dmesg`, journal, and optional FSM graphs).

## 2. Host PC Requirements

Run hardware stations on Linux (Debian or Ubuntu recommended for `udev`, `usbsdmux`, and SocketCAN).

- **Python**: `>= 3.11`
- **System packages**:
  - `libgpiod-dev` for physical E-Stop monitoring
  - `libvisa-dev` for SCPI power supplies
  - `mfgtools` (`uuu`) for NXP Serial Downloader and Toradex TEZI RAM loading
  - `dfu-util` for TI AM62 USB DFU recovery (`0451:6165` -> `1b67:4000`)
  - `usbsdmux` for Linux Automation USB-SD-Mux control and `sdFST` recovery GPIO (`recovery_gpio = 0 | 1`)
  - `udisksctl` (`udisks2`) and `util-linux` (`findmnt`, `lsblk`) for removable media formatting and mounting
- **User permissions**: Add the test operator account to `dialout` and `input`, and install USB recovery udev rules for NXP (`1fc9`), TI AM62 (`0451:6165`, `1b67`), and USB-SD-Mux (`99-usbsdmux.rules`).

```bash
# Example NXP udev rule install
wget https://raw.githubusercontent.com/nxp-imx/mfgtools/master/uuu/uuu.rules -O /tmp/uuu.rules
sudo cp /tmp/uuu.rules /etc/udev/rules.d/99-uuu.rules
sudo udevadm control --reload-rules
sudo udevadm trigger
```

## 3. Installation and Development

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip setuptools wheel

# Full developer and lab install
pip install -e ".[all]"

# Unit and integration tests (offline)
.venv/bin/python3 -m pytest -q

# Linter check
.venv/bin/ruff check src/ tests/
```

## 4. Image Profiles (`DEBUG` vs `RELEASE`)

Keep hardware wiring in per-board `station_env.toml` files and put software variant differences under `[image_profiles.<mode>]` (`debug` and `release`).

- Select a mode at runtime with `--image-mode=debug` (default) or `--image-mode=release`.
- `apply_image_profile()` overrides `tezi_provisioning.os_ram_loader.payload_uri` and `state_machine` fields (`immutable_rootfs`, `storage_data_encrypted`, `os_password`).
- For `RELEASE` images that prompt for a UART root password, pass `--os-password` or set `MES_OS_PASSWORD`.
- `EmbeddedLinuxStateMachine.event_wait_for_os_shell()` raises `StateMachineError` at once if the DUT displays a `Password:` prompt without a configured password.
- Projects can call `dut_state_machine.register_context_validator(fn)` to verify rootfs read-only status, encrypted mounts, and image mode inside `boot_to_os()`.

## 5. Writing Hardware Tests and Profiling

Tests run synchronously through `dut_transport.safe_run(...)` and standard fixtures.

```python
import pytest
from pytest_mes_core.state_machine import DutState
from pytest_mes_core.telemetry.profiler import HardwareProfiler


@pytest.mark.requires_state(DutState.OS_USERLAND)
@pytest.mark.hardware_retry(retries=2)
def test_emmc_and_thermal_profile(dut_transport, psu_hardware, mes_record):
    with HardwareProfiler(dut_transport, psu_hardware, interval_s=0.5) as profiler:
        res = dut_transport.safe_run("echo MES_OK", timeout_s=10.0, check_exit_code=True)
        assert res.stdout.strip() == "MES_OK"

    summary = profiler.summarize()
    mes_record.metrics.update(summary)
    assert summary.get("peak_current_a", 0.0) < 3.0
    assert summary.get("peak_temp_c", 0.0) < 85.0
```

Set `enable_data_logging = true` under `[psu_hardware]` to capture session-wide SCPI power logs.

## 6. Entry Points and Further Documentation

- `pytest <suite> -p mes_core --operator-id=OP-01 --env-config=<toml>` -- Run a station test suite.
- `mes-gui` -- Start the FastAPI + WebSocket web server.
- `mes-gui-desktop` -- Start the CustomTkinter operator desktop application.
- `pytest-mes-mcp` -- Start the FastMCP server for AI agent station control.

See [AGENTS.md](AGENTS.md) for API, fixture, and MCP tool details. See [projects/evse-board-pytest/README.md](projects/evse-board-pytest/README.md) for EVSE carrier board flashing, NVMEM, and calibration instructions.
