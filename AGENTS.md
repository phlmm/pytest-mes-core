# AGENTS.md -- Guide to pytest-mes-core

This document tells AI agents and engineers how `pytest-mes-core` works and how to use its Python APIs, pytest fixtures, hardware configuration, and MCP server tools.

## 1. Overview

`pytest-mes-core` (v0.3.1, Python >= 3.11, `src/` layout) is a synchronous Hardware-in-the-Loop (HIL) validation and Manufacturing Execution System (MES) framework built as a `pytest` plugin (`pytest11` entry point `mes_core`). It enforces a strict Host vs. Target boundary: Python tests, state machines, power control, and host adapters run on the Host PC, while the Device Under Test (DUT) runs standard POSIX shell commands or bare-metal firmware targets.

## 2. Package Layout

```text
src/pytest_mes_core/
  config/          Pydantic v2 BOM schemas (StationEnvironment, extra="forbid")
  transports/      Synchronous DUT links: SSH, Serial/UART, Failover, MQTT, UDP, SWD, MockTransport
  protocols/       Target validators (Ethernet, CAN, I2C, SPI, GPIO, eFuse, MMIO, RAM, Storage, U-Boot, SWUpdate, RPC)
  provisioning/    Silicon flashing (uuu/TI DFU + TEZI, bmaptool, probe-rs/pyOCD/OpenOCD, IPECMD or pk2cmd (`flasher` key in `[microchip_targets.<key>]`), PKI, secure HTTP fetch)
  host_adapters/   Host USB/GPIO adapters (HID barcode scanner, SD-Mux, E-Stop GPIO, CAN, RS485, OpenOCD, Renode, fcntl mutex)
  instruments/     Lab power supplies (FNIRSI DPS-150, SCPI Rigol/Keysight, virtual Renode PSU, live sweeper, SNTP, MQTT bearer ctrl)
  telemetry/       Result sinks (JSONL stream, Developer Markdown, Operator TXT receipt, HTML report hooks, profiler, JTAG dump)
  plugins/         Pytest integration (CLI options, hardware fixtures, FSM orchestrator, manifest scraper, telemetry wrapper)
  mcp/             FastMCP server (`pytest-mes-mcp`) and multi-station session manager
  gui/             FastAPI + WebSocket backend (`mes-gui`), CustomTkinter desktop app (`mes-gui-desktop`), React UI
  events.py        pluggy EventBus (`PromptDetected`, `PanicDetected`, `MilestoneReached`, `IdleTick`, `BootDataReceived`)
  manifest.py      ManifestScraper for SoC, serials, MACs, RAM, and eMMC geometry
  state_machine.py EmbeddedLinuxStateMachine (POWER_OFF, ENERGIZED, BOOTLOADER, OS_USERLAND, RECOVERY, DIRTY)
  mcu_state_machine.py, mcu_app_state.py, mcu_log_parser.py
```

## 3. Running Tests

### Developing `pytest-mes-core` itself
`pyproject.toml` configures `addopts = "-p no:mes_core -v --tb=short"` so internal unit tests run without requiring `--operator-id` or physical hardware. Always invoke tests and lint through the project virtual environment:

```bash
.venv/bin/python3 -m pytest tests/unit -n auto -q
.venv/bin/python3 -m pytest -q
.venv/bin/ruff check src/ tests/
.venv/bin/mypy src/
cd gui/frontend && npm run dev    # Vite dev server on :5173
cd gui/frontend && npm run lint   # Frontend ESLint check
```

Plugin hooks, fixtures, and CLI options in `src/pytest_mes_core/plugins/` are tested via `pytester` subprocess runs (see `tests/integration/test_plugin.py`).

### Running Factory or Bring-up Suites Against Real Hardware
Downstream test suites enable the plugin (`mes_core` entry point loads automatically outside this repo, or explicitly with `-p mes_core`):

```bash
# Generate a starter station_env.toml
pytest --generate-mes-config -p mes_core --operator-id=OP-01

# Run hardware tests against a configured jig
pytest projects/my_board/ -p mes_core --operator-id=OP-01 --env-config=station_env.toml

# Run using MockTransport in CI without physical hardware
pytest projects/my_board/ -p mes_core --operator-id=CI --mock-hardware
```

Available CLI options (`src/pytest_mes_core/plugins/core_config.py`):

| Option | Default | Description |
|:---|:---|:---|
| `--operator-id` | Required | Technician or pipeline ID written to telemetry filenames and records |
| `--env-config` | `station_env.toml` | Path to station TOML config |
| `--board-serial` | `UNKNOWN` | Initial DUT serial number for traceability |
| `--work-order` | `UNKNOWN` | Manufacturing work order string |
| `--generate-mes-config` | `False` | Write default `station_env.toml` template and exit |
| `--hold-on-fail` | `False` | Pause and keep hardware powered on when a test fails |
| `--mock-hardware` | `False` | Inject `MockTransport` instead of physical serial/SSH links |
| `--image-mode` | `debug` | Select `[image_profiles.<mode>]` profile (`debug` or `release`) |
| `--os-password` | `None` | Root login password for `release` images (overrides `MES_OS_PASSWORD`) |
| `--calibration-git-*` | `None` | Git auth flags for calibration repositories (`token`, `user`, `ignore-ssl`, `client-cert`, `client-key`) |

## 4. Station Configuration (`station_env.toml`)

`StationEnvironment` (`src/pytest_mes_core/config/station.py`) rejects unknown keys (`extra="forbid"`). Key sections:
- `[station_meta]`: `facility`, `jig_id`, `environment`
- `[telemetry]`: `enabled`, `exporter_type`, `log_directory`
- `[state_machine]`: `enabled`, `bootloader_prompt`, `os_login_prompt`, `os_shell_prompt`, `os_user`, `os_password`, `cold_boot_timeout_s`, `boot_time_limit_s`, `max_inrush_current_a`, `autoboot_enabled`, `target_voltage`, `gpio_reset_pin`, `gpio_recovery_pin`, `boot_straps_gpio_map`, `storage_data_encrypted`
- `[psu_hardware]`: `enabled`, `vendor` (`"fnirsi"`, `"rigol"`, `"keysight"`), `serial_port` / `visa_resource`, `default_voltage`, `default_current`
- `[host_serial.<key>]`: `port`, `baudrate`, `timeout_s`, `os_shell_prompt`
- `[ssh_targets.<key>]`: `ip_address`, `user`, `password` / `identity_file`, `port`
- `[image_profiles.<mode>]`: `payload_uri`, `payload_sha256`, `immutable_rootfs`, `storage_data_encrypted`, `require_password`
- `[i2c_eeprom.<key>]`: `bus`, `address`, `dut_device`
- `[usb_sd_mux.<key>]`: `serial_id`, `host_block_device`, `image_flash_timeout_s`, `recovery_gpio` (`0` or `1` on `sdFST`)
- Hardware tables: `[ethernet.<key>]`, `[can_bus.<key>]`, `[uart.<key>]`, `[tezi_provisioning.<key>]`, `[probe_rs_targets.<key>]`, `[pyocd_targets.<key>]`, `[jtag_targets.<key>]`, `[microchip_targets.<key>]`, `[boot_profilers.<key>]`, `[host_mqtt.<key>]`, `[udp_logs.<key>]`, `[gpio_loopback.<key>]`, `[mmio_registers.<key>]`, `[adc.<key>]`, `[dac.<key>]`, `[e_stop]`, `[bootstrap]`, `[time_sync]`

### Image Profiles and Recovery Overrides
- When `[image_profiles.<mode>]` is configured, `apply_image_profile()` overrides `tezi_provisioning.os_ram_loader.payload_uri` and `state_machine` fields (`immutable_rootfs`, `storage_data_encrypted`, `os_password`).
- For `release` mode, set `MES_OS_PASSWORD` or pass `--os-password` if UART login prompts for a password. Baked Dropbear SSH keys do not require a password.
- `EmbeddedLinuxStateMachine.event_wait_for_os_shell()` always listens for `Password:` prompts and raises `StateMachineError` at once if no password is configured.
- When an enabled `[usb_sd_mux.<key>]` defines `recovery_gpio`, `orchestrator.py` injects `SdMuxRecoveryStrategy` with at least a `5.0s` `recovery_latch_time_s`.

## 5. Pytest Fixtures, Markers, and Python APIs

### Core Fixtures
- `mes_env` (`session`): Validated `StationEnvironment` loaded from `--env-config`.
- `operator_id` (`session`): Operator string from `--operator-id`.
- `telemetry_sink` (`session`): `CompositeTelemetryExporter` managing JSONL, Markdown, and TXT receipt files.
- `psu_hardware` (`session`): Initialized power supply (`DPS150` or `ScpiPowerSupply`).
- `serial_client` (`session`): Primary `EphemeralSerialClient`.
- `ssh_client` (`session`): Primary `EphemeralSSHClient`.
- `dut_transport` (`session`): Active transport (`FailoverTransport` over SSH + Serial, single transport, or `MockTransport` with `--mock-hardware`).
- `dut_state_machine` (`session`): `EmbeddedLinuxStateMachine` bound to PSU, serial, SSH, and optional boot profiler.
- `enforce_physical_state` (`function`, `autouse`): Reads `@pytest.mark.requires_state` and transitions the DUT before each test.
- `dut_manifest_scraper` / `dut_manifest`: Harvests SoC, serial numbers, MACs, RAM, and eMMC geometry in `OS_USERLAND`.
- `ensure_dut_manifest_cached(...)` (`pytest_mes_core.plugins.manifest`): Helper shared by `dut_manifest` and project autouse hooks to cache the scraped manifest once per session.
- `mes_record` (`function`, `autouse`): `TestRecord` bound to the active test. Populate `mes_record.metrics[...]` or call `mes_record.absorb(validator_result)`.

### Lifecycle, Failover, and Target Portability Rules
- **Pytest 9 Fixture Teardown Rule**: Never call `request.getfixturevalue("dut_manifest")` inside a fixture `finally:` teardown block when that fixture did not run during setup. Pytest 9 raises `AssertionError` while unwinding dynamically added function-scoped fixtures during teardown. Declare `dut_transport`, `dut_state_machine`, `dut_manifest_scraper`, and `telemetry_sink` upfront in the fixture signature, and call `ensure_dut_manifest_cached(...)` directly.
- **Context Validators and Failover Promotion**: Register OS checks with `dut_state_machine.register_context_validator(fn)`. Raising `StateMachineError` aborts `boot_to_os()`. After `boot_to_os()` connects primary SSH, `orchestrator.py` calls `_promote_failover_if_primary_ready(config)` to clear `FailoverTransport.is_failed_over` before test bodies run.
- **Embedded Target Portability**: Minimal Yocto or BusyBox images often omit `findmnt`, `dmsetup`, `python3`, and coreutils `base64`. Inspect `/proc/mounts` instead of running `findmnt`, check `/sys/block/dm-*/dm/uuid` and `/sys/block/dm-*/dm/name` before `dmsetup`, and write target files atomically with chunked hex `printf`, `xxd -r -p`, `mv`, and `sync`.
- **Project Specifics**: See `projects/evse-board-pytest/AGENTS.md` for EVSE carrier board SoM profiles, `libevse_nvmem` (`evse-nvmem-tool`), and calibration rules.
- **Typing and Structured Logging**: Enforce `mypy --strict` across `src/`; model transports with structural `Protocol` classes (`DutTransport`) rather than base-class inheritance, and emit logs through `structlog` (`mes_core.*` logger names).
- **UART Event Stream Fallthrough**: `UartEventStream` yields an `IdleTick` event after ~1 s of RX silence. Consumer loops matching events with `isinstance` chains must let unknown event types fall through without error.
- **Authoritative Telemetry Outcomes**: Use `TestRecord.outcome` (`passed`, `failed`, `skipped`, `unknown`) as the authoritative result in telemetry sinks. `record.passed` is `False` on skipped tests, so never derive failure counts from `not record.passed`.
- **Optional Hardware Extras**: Keep imports of platform- or jig-specific drivers (`evdev`, `gpiod`, `pyocd`, `usbsdmux`) lazy or guarded so core modules import cleanly on any host OS.

### Markers and Examples

```python
import pytest

@pytest.mark.requires_state("OS_USERLAND")
@pytest.mark.hardware_retry(retries=2)
def test_emmc_health(dut_transport, mes_record):
    from pytest_mes_core.protocols.block_storage import BlockDeviceValidator

    res = BlockDeviceValidator.verify_emmc_health(dut_transport, "/dev/mmcblk0")
    mes_record.absorb(res, prefix="emmc")
    assert res.passed, res.error_msg
```

Valid states for `@pytest.mark.requires_state(...)` (`DutState`): `POWER_OFF`, `ENERGIZED`, `BOOTLOADER`, `OS_USERLAND`, `RECOVERY`, `DIRTY`.

Core transport pattern:
- Call `res = dut_transport.safe_run(cmd, timeout_s=30.0, check_exit_code=False, sensitive=False)` -> returns `CommandResult(command, stdout, stderr, exited, ok, duration_s)`.
- Always set `sensitive=True` when commands contain keys, tokens, or passwords so serial and SSH transports mask logs and forensic journals.
- Use `pytest_mes_core.transports.mock.MockTransport` in unit tests.

## 6. MCP Server (`pytest-mes-mcp`)

The MCP server exposes stateful live-station control for AI agents over stdio via `pytest-mes-mcp` (`src/pytest_mes_core/mcp/server.py`, backed by `StationManager` in `station_manager.py`).

### Running the MCP Server

```bash
# Installed entrypoint
pytest-mes-mcp

# Direct module execution from repo venv
.venv/bin/python3 -m pytest_mes_core.mcp.server
```

Example `.mcp.json` / MCP client entry:

```json
{
  "mcpServers": {
    "pytest-mes-core": {
      "command": "/path/to/pytest-mes-core/.venv/bin/python3",
      "args": ["-m", "pytest_mes_core.mcp.server"]
    }
  }
}
```

Typical workflow:
1. Call `station_discover()` to locate USB-UART adapters and NXP/TI USB recovery devices.
2. Call `station_connect(station_id="bench1", config_path="/path/to/station_env.toml")`.
3. Drive power or boot state (`fsm_boot_to_os`, `fsm_boot_to_bootloader`, `fsm_boot_to_recovery`, `fsm_power_off`, `fsm_energize`) or PSU controls.
4. Execute board commands, file I/O, or protocol validators (`board_run`, `manifest_harvest`, `validate_*`, `kernel_dmesg`, `i2c_*`, `uboot_*`).
5. Call `station_disconnect(station_id="bench1")` to power off the PSU, restore SD-Mux routing to `"dut"`, and close transports cleanly.

### MCP Tools (51 Tools)

Every tool result is a dict with `ok` (bool) and, on failure, `error`; exceptions come back as results too. A station runs one tool call at a time: a second call on a busy station is refused after 2 s with the name of the running tool (`fsm_state` and `watchdog_status` never wait). `stdout`, `stderr` and `output` are capped at 64 KiB, keeping the end, and listed in `truncated`. `flash_tezi`, `flash_microchip` and `pytest_run` send MCP progress notifications when the client asks for them.

**Station Lifecycle**
- `station_connect(station_id, config_path, image_mode="", os_password="")`: Load TOML config (with optional `[image_profiles.<mode>]`) and open transports, PSU, SWD probe, FSM, SD-Mux, and watchdog. Holds host-wide locks on the bench's serial ports and SSH hosts until disconnect, and refuses with `Bench busy` (naming the holder's PID) while another MCP session holds them.
- `station_disconnect(station_id)`: Stop watchdog, turn off PSU output, switch SD-Mux to `"dut"`, disconnect SWD and transports.
- `station_list()`: List connected station IDs, FSM states, transports, and PSU flags.
- `station_status(station_id)`: Return FSM state, transport type, connection flags, PSU V/I, and watchdog panic state.
- `station_discover()`: Scan `/dev/ttyUSB*`, `/dev/ttyACM*`, `/dev/serial/by-id/*`, and `lsusb` recovery VIDs.

**State Machine Control**
- `fsm_state(station_id)`: Return current FSM state and heartbeat liveness.
- `fsm_boot_to_os(station_id)`: Transition DUT from any state to `OS_USERLAND`.
- `fsm_boot_to_bootloader(station_id)`: Transition DUT to `BOOTLOADER` (U-Boot prompt).
- `fsm_boot_to_recovery(station_id)`: Assert recovery strap and reboot DUT into `RECOVERY` mode.
- `fsm_power_off(station_id)`: Safely cut DUT power via FSM or direct PSU fallback.
- `fsm_energize(station_id)`: Apply power to DUT via FSM or direct PSU fallback.
- `fsm_mark_dirty(station_id)`: Mark FSM state `DIRTY` to force a cold reboot on next transition.

**Command Execution, Files, and Manifest**
- `board_run(station_id, command, timeout=30.0, check_exit_code=True, retry_on_failover=False)`: Run shell command over primary/failover transport (`ok=False` on non-zero exit). If SSH drops mid-command it returns an error instead of re-running on UART; set `retry_on_failover=True` only for read-only or idempotent commands.
- `board_run_ssh(station_id, command, timeout=30.0, check_exit_code=True)`: Run command strictly over SSH.
- `board_run_serial(station_id, command, timeout=30.0, check_exit_code=True)`: Run command strictly over serial UART.
- `board_expect(station_id, pattern, timeout=30.0)`: Wait for literal substring on ANSI-stripped serial stream.
- `board_raw_write(station_id, data)`: Write raw UTF-8 text to serial port.
- `manifest_harvest(station_id)`: Harvest board serials, MAC addresses, SoC model, RAM size, and eMMC info.
- `board_read_file(station_id, path, max_bytes=65536, binary=False)`: Read up to `max_bytes` from the start of a file (`truncated`, `size_bytes`); `binary=True` returns hex via `xxd -p`.
- `board_write_file(station_id, path, content)`: Write text atomically via chunked `printf` octal escapes to `<path>.mcp_tmp`, then `mv` (no `base64`/`xxd` needed on the target).
- `board_file_exists(station_id, path)`: Check path existence via `test -e`.

**Protocol Validators**
- `validate_ethernet_link(station_id, interface_key="primary")`: Verify PHY carrier lock and negotiated speed.
- `validate_ethernet_throughput(station_id, interface_key="primary")`: Measure MAC/DMA throughput via `iperf3` (reports plainly when `iperf3` is missing on the host or target).
- `validate_can_bus(station_id, can_iface="can0", configure=False, bitrate=500000)`: Read-only check of controller state (`ERROR-ACTIVE`), bitrate and error counters. `configure=True` first resets the interface to `bitrate`, interrupting services on the bus.
- `validate_i2c_bus(station_id, bus=0)`: Run `i2cdetect` and return discovered hex addresses.
- `validate_emmc_health(station_id, device_path="")`: Inspect eMMC EXTCSD lifetime and Pre-EOL fields; an empty `device_path` picks the `mmcblk` device whose card type is MMC (not the SD card).
- `validate_block_throughput(station_id, mount_point="/mnt/sdcard", test_file_size_mb=50, min_write_mbps=10.0)`: Measure `fdatasync` physical write speed.
- `validate_ram(station_id, size_mb=50, loops=1)`: Run `memtester` and check EDAC counters (reports plainly when `memtester` is not on the image).
- `validate_gpio_loopback(station_id, loopback_key="primary")`: Test TX -> RX propagation on a `[gpio_loopback.<key>]` pair.

**Hardware Buses and Sysfs**
- `i2c_read_byte(station_id, bus, chip_addr, reg_addr)`: Read a register byte via `i2cget`.
- `i2c_write_byte(station_id, bus, chip_addr, reg_addr, value)`: Write a register byte via `i2cset`.
- `sysfs_read(station_id, path)`: Read a `/sys/` attribute file.
- `sysfs_write(station_id, path, value)`: Write a value to a `/sys/` attribute file.

**Power Supply Control**
- `psu_enable_output(station_id)`: Enable bench PSU output.
- `psu_disable_output(station_id)`: Disable bench PSU output.
- `psu_set_voltage(station_id, voltage, force=False)`: Set PSU target voltage (V). Refused above the station's `[psu_hardware] default_voltage` / `[state_machine] target_voltage` + 10 % unless `force=True`.
- `psu_set_current_limit(station_id, current, force=False)`: Set PSU current limit (A). Refused above `default_current` + 10 % unless `force=True`.
- `psu_measure(station_id)`: Measure output voltage and current (plus power, temperature, input voltage on DPS-150).

**Provisioning and Flashing**
- `sd_mux_set_mode(station_id, mode, mux_key="factory_media")`: Switch USB-SD-Mux to `"host"`, `"dut"`, or `"off"`.
- `flash_tezi(station_id, image_path="", tezi_key="os_ram_loader", image_mode="", payload_uri="", mux_key="factory_media", stage_sd_mux=None)`: Stage TEZI payload onto SD-Mux if available, enter recovery, push TEZI over NXP UUU / TI DFU, and fall back to USB NCM HTTP feed when removable media is undetected.
- `flash_microchip(station_id, target_key="pic18_coprocessor", firmware_path="")`: Flash Microchip PIC targets via `ipecmd` or `pk2cmd` under the hardware USB bus mutex.
- `pytest_run(station_id, tests=None, image_mode="", operator_id="MCP-AGENT", timeout_s=3600)`: Disconnect the station (DUT powered off), run the real suite (default: the folder holding the station TOML) and return `passed` (false for failures and for incomplete runs), counts, `failed_tests`, new HTML `reports` and the output tail. Call `station_connect` again afterwards.
- `flash_mcu(station_id, firmware_path, base_address=0x08000000)`: Flash `.bin`/`.hex`/`.elf` onto MCU via SWD/JTAG (`probe-rs`, `pyOCD`, `OpenOCD`).

**U-Boot Shell**
- `uboot_env_get(station_id, variable)`: Read a U-Boot env var (`printenv`).
- `uboot_env_set(station_id, variable, value)`: Set a U-Boot env var (`setenv`).
- `uboot_save_env(station_id)`: Save RAM U-Boot env to persistent flash (`saveenv`).
- `uboot_ping(station_id, ip)`: Ping an IP address from the U-Boot shell.

**Kernel Debug and Watchdog**
- `kernel_dmesg(station_id, filter_pattern="", lines=50)`: Filter `dmesg` using extended regex (`grep -iE --`) and tail lines.
- `kernel_config_check(station_id, config_name)`: Inspect `/proc/config.gz` with `zcat | grep -w`.
- `device_tree_read(station_id, path)`: Read a property under `/proc/device-tree` or `/sys/firmware/devicetree/base`.
- `watchdog_status(station_id)`: Query UART kernel panic watchdog state (`is_panicked`, `is_muted`).

### MCP Resources (3 URIs)
- `stations://list`: JSON list of connected stations and FSM states.
- `station://{station_id}/state`: JSON object with current FSM state for `station_id`.
- `station://{station_id}/config`: JSON dump of `StationEnvironment` for `station_id`.

### MCP Prompts (2 Templates)
- `board_health_check(station_id)`: Non-destructive checklist across FSM, manifest, kernel, Ethernet, eMMC, I2C, watchdog, and `dmesg`.
- `debug_boot_failure(station_id)`: Diagnostic flow across PSU measurement, watchdog, power cycle, serial login wait, `dmesg`, and device tree model.
