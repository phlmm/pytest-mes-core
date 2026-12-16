"""MCP server for pytest-mes-core - agent access to embedded test stations."""

from __future__ import annotations

import functools
import inspect
import json
import posixpath
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, TypeVar, cast

import structlog
from mcp.server.mcpserver import Context, MCPServer

from pytest_mes_core.mcp.station_manager import StationManager
from pytest_mes_core.transports.base import TransportConnectionError, TransportError, TransportTimeoutError

logger = structlog.get_logger("mes_core.mcp.server")

_SERVER_DESCRIPTION = (
    "Manufacturing execution & hardware validation engine for embedded systems. "
    "Connect to test stations with embedded Linux boards and MCUs, "
    "drive state machines, execute commands over SSH/UART failover, "
    "run hardware protocol validators, control power supplies, "
    "flash firmware, and collect factory telemetry."
)
try:
    mcp = MCPServer("pytest-mes-core", description=_SERVER_DESCRIPTION)
except TypeError:
    mcp = MCPServer("pytest-mes-core")

manager = StationManager()

MAX_TEXT_CHARS = 64 * 1024  # keeps a runaway log from flooding the agent's context
STATION_BUSY_WAIT_S = 2.0


def _normalize(result: Any) -> Any:
    """Give every dict result the same `ok` / `error` keys and cap long text fields (keeping the end)."""
    if not isinstance(result, dict):
        return result
    res = dict(result)
    err = res.get("error") or res.get("error_msg")
    if "ok" not in res:
        res["ok"] = bool(res.get("success", res.get("passed", not err)))
    if err and not res.get("error"):
        res["error"] = err
    capped = [k for k in ("stdout", "stderr", "output") if isinstance(res.get(k), str) and len(res[k]) > MAX_TEXT_CHARS]
    for k in capped:
        res[k] = res[k][-MAX_TEXT_CHARS:]
    if capped:
        res["truncated"] = capped
    return res


_Tool = TypeVar("_Tool", bound=Callable[..., Any])


def tool(locked: bool = True) -> Callable[[_Tool], _Tool]:
    """Register an MCP tool that runs one call at a time per station and returns a uniform result.

    Args:
        locked: False only for tools that read in-memory state and never touch hardware.
    """

    def decorator(fn: _Tool) -> _Tool:
        sig = inspect.signature(fn)

        @functools.wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            station_id = sig.bind_partial(*args, **kwargs).arguments.get("station_id")
            try:
                if not locked or station_id is None:
                    return _normalize(fn(*args, **kwargs))
                with manager.station_call(station_id, fn.__name__, STATION_BUSY_WAIT_S):
                    return _normalize(fn(*args, **kwargs))
            except Exception as e:
                return {"ok": False, "error": f"{type(e).__name__}: {e}"}

        return cast(_Tool, mcp.tool()(wrapper))

    return decorator


def _progress(ctx: Context | None, step: float, total: float, message: str) -> None:
    """Report progress from a tool's worker thread; a no-op when the client did not ask for it."""
    if ctx is None:
        return
    try:
        import anyio.from_thread

        anyio.from_thread.run(ctx.report_progress, step, total, message)
    except Exception as e:
        logger.debug("progress_report_failed", error=str(e))


# --- Station Lifecycle ---

@tool()
def station_connect(
    station_id: str,
    config_path: str,
    image_mode: str = "",
    os_password: str = "",
) -> dict[str, Any]:
    """Connect to a test station by loading its configuration TOML.

    Args:
        station_id: Unique identifier for this station session.
        config_path: Path to station_env.toml file.
        image_mode: Optional [image_profiles.<mode>] profile (e.g. 'debug', 'release', 'emc-test').
        os_password: Optional root password override for release profiles.
    """
    return manager.connect(
        station_id,
        Path(config_path),
        image_mode=image_mode or None,
        os_password=os_password or None,
    )


@tool()
def station_disconnect(station_id: str) -> dict[str, Any]:
    """Disconnect from a station, safely power off, and release hardware resources.

    Args:
        station_id: Station identifier.
    """
    return manager.disconnect(station_id)


@tool()
def station_list() -> list[dict[str, Any]]:
    """List all connected stations with their current FSM state."""
    return manager.list_stations()


@tool()
def station_status(station_id: str) -> dict[str, Any]:
    """Get detailed station status: FSM state, transport status, PSU readings.

    Args:
        station_id: Station identifier.
    """
    return manager.get_status(station_id)


@tool()
def station_discover() -> dict[str, Any]:
    """Auto-discover connected hardware (serial TTY ports and USB recovery devices)."""
    return manager.discover()


# --- State Machine Control ---

@tool(locked=False)
def fsm_state(station_id: str) -> dict[str, Any]:
    """Get the current physical state of the board.

    Args:
        station_id: Station identifier.
    """
    station = manager.get_station(station_id)
    fsm = station.get("fsm")
    if fsm is None:
        return {"state": "NO_FSM", "error": "No State Machine configured for this station"}
    state_name = fsm.state.name if hasattr(fsm.state, "name") else str(fsm.state)
    is_alive = None
    if hasattr(fsm, "verify_heartbeat"):
        try:
            is_alive = fsm.verify_heartbeat()
        except Exception:
            is_alive = False
    return {
        "state": state_name,
        "is_alive": is_alive,
    }


@tool()
def fsm_boot_to_os(station_id: str) -> dict[str, Any]:
    """Boot the board from any state to Linux OS_USERLAND prompt.

    Args:
        station_id: Station identifier.
    """
    station = manager.get_station(station_id)
    fsm = station.get("fsm")
    if fsm is None:
        return {"success": False, "error": "No State Machine configured"}
    try:
        fsm.boot_to_os()
        state_name = fsm.state.name if hasattr(fsm.state, "name") else str(fsm.state)
        return {"success": True, "state": state_name}
    except Exception as e:
        return {"success": False, "error": str(e)}


@tool()
def fsm_boot_to_bootloader(station_id: str) -> dict[str, Any]:
    """Boot to U-Boot prompt, intercepting autoboot.

    Args:
        station_id: Station identifier.
    """
    station = manager.get_station(station_id)
    fsm = station.get("fsm")
    if fsm is None:
        return {"success": False, "error": "No State Machine configured"}
    try:
        fsm.boot_to_bootloader()
        state_name = fsm.state.name if hasattr(fsm.state, "name") else str(fsm.state)
        return {"success": True, "state": state_name}
    except Exception as e:
        return {"success": False, "error": str(e)}


@tool()
def fsm_boot_to_recovery(station_id: str) -> dict[str, Any]:
    """Enter SoC recovery/SDP mode for USB flashing.

    Args:
        station_id: Station identifier.
    """
    station = manager.get_station(station_id)
    fsm = station.get("fsm")
    if fsm is None:
        return {"success": False, "error": "No State Machine configured"}
    try:
        fsm.boot_to_recovery()
        state_name = fsm.state.name if hasattr(fsm.state, "name") else str(fsm.state)
        return {"success": True, "state": state_name}
    except Exception as e:
        return {"success": False, "error": str(e)}


@tool()
def fsm_power_off(station_id: str) -> dict[str, Any]:
    """Safely drop power to the DUT.

    Args:
        station_id: Station identifier.
    """
    station = manager.get_station(station_id)
    fsm = station.get("fsm")
    try:
        if fsm is None:
            # Fallback to direct PSU control if no FSM
            psu = station.get("psu")
            if psu:
                psu.disable_output()
                return {"success": True, "state": "POWER_OFF_DIRECT"}
            return {"success": False, "error": "Neither FSM nor PSU configured"}
        fsm.power_off()
        state_name = fsm.state.name if hasattr(fsm.state, "name") else str(fsm.state)
        return {"success": True, "state": state_name}
    except Exception as e:
        return {"success": False, "error": str(e)}


@tool()
def fsm_energize(station_id: str) -> dict[str, Any]:
    """Apply power to the DUT.

    Args:
        station_id: Station identifier.
    """
    station = manager.get_station(station_id)
    fsm = station.get("fsm")
    try:
        if fsm is None:
            psu = station.get("psu")
            if psu:
                psu.enable_output()
                return {"success": True, "state": "ENERGIZED_DIRECT"}
            return {"success": False, "error": "Neither FSM nor PSU configured"}
        fsm.energize()
        state_name = fsm.state.name if hasattr(fsm.state, "name") else str(fsm.state)
        return {"success": True, "state": state_name}
    except Exception as e:
        return {"success": False, "error": str(e)}


@tool()
def fsm_mark_dirty(station_id: str) -> dict[str, Any]:
    """Mark state as DIRTY, forcing cold reboot on next transition.

    Args:
        station_id: Station identifier.
    """
    station = manager.get_station(station_id)
    fsm = station.get("fsm")
    if fsm is None:
        return {"success": False, "error": "No State Machine configured"}
    try:
        fsm.mark_dirty()
        return {"success": True, "state": "DIRTY"}
    except Exception as e:
        return {"success": False, "error": str(e)}


# --- Command Execution ---

@tool()
def board_run(
    station_id: str,
    command: str,
    timeout: float = 30.0,
    check_exit_code: bool = True,
    retry_on_failover: bool = False,
) -> dict[str, Any]:
    """Execute a shell command on the board via failover transport (SSH with UART fallback).

    Args:
        station_id: Station identifier.
        command: Shell command to execute.
        timeout: Maximum seconds to wait.
        check_exit_code: If true, marks ok=False on non-zero exit code.
        retry_on_failover: Re-run the command on UART if SSH drops mid-command. Only for read-only or
            idempotent commands: the first attempt may already have run.
    """
    station = manager.get_station(station_id)
    transport = station.get("transport")
    if transport is None:
        return {"error": "No shell transport configured"}
    if not getattr(transport, "is_connected", True) and hasattr(transport, "connect"):
        try:
            transport.connect()
        except Exception as e:
            return {"error": f"Transport is offline: {e}"}
    try:
        result = transport.safe_run(
            command, timeout_s=timeout, check_exit_code=False, auto_retry=retry_on_failover
        )
    except TransportConnectionError as e:
        msg = (
            f"Link lost mid-command ({e}); it may or may not have run on the board. Check its effect, "
            "then re-run (pass retry_on_failover=True only for read-only or idempotent commands)."
        )
        return {"command": command, "stdout": "", "stderr": msg, "exit_code": -1, "ok": False, "duration_s": 0.0, "error": msg}
    except Exception as e:
        return {
            "command": command,
            "stdout": "",
            "stderr": str(e),
            "exit_code": -1,
            "ok": False,
            "duration_s": 0.0,
            "error": str(e),
        }
    return {
        "command": result.command,
        "stdout": result.stdout,
        "stderr": result.stderr,
        "exit_code": result.exited,
        "ok": result.ok,
        "duration_s": result.duration_s,
    }


@tool()
def board_run_ssh(
    station_id: str,
    command: str,
    timeout: float = 30.0,
    check_exit_code: bool = True,
) -> dict[str, Any]:
    """Execute a shell command strictly over the SSH transport.

    Args:
        station_id: Station identifier.
        command: Shell command to execute.
        timeout: Maximum seconds to wait.
        check_exit_code: Deprecated compatibility flag; non-zero commands return ok=False without raising.
    """
    station = manager.get_station(station_id)
    ssh = station.get("ssh")
    if not ssh:
        return {"error": "SSH transport is not configured"}
    if not ssh.is_connected:
        try:
            ssh.connect()
        except Exception as e:
            return {"error": f"SSH transport is offline: {e}"}
    try:
        result = ssh.safe_run(command, timeout_s=timeout, check_exit_code=False)
    except Exception as e:
        return {
            "command": command,
            "stdout": "",
            "stderr": str(e),
            "exit_code": -1,
            "ok": False,
            "duration_s": 0.0,
            "error": str(e),
        }
    return {
        "command": result.command,
        "stdout": result.stdout,
        "stderr": result.stderr,
        "exit_code": result.exited,
        "ok": result.ok,
        "duration_s": result.duration_s,
    }


@tool()
def board_run_serial(
    station_id: str,
    command: str,
    timeout: float = 30.0,
    check_exit_code: bool = True,
) -> dict[str, Any]:
    """Execute a shell command strictly over the UART serial transport.

    Args:
        station_id: Station identifier.
        command: Shell command to execute.
        timeout: Maximum seconds to wait.
        check_exit_code: Deprecated compatibility flag; non-zero commands return ok=False without raising.
    """
    station = manager.get_station(station_id)
    serial = station.get("serial")
    if not serial:
        return {"error": "Serial transport is not configured"}
    if not serial.is_connected:
        try:
            serial.connect()
        except Exception as e:
            return {"error": f"Serial transport is offline: {e}"}
    try:
        result = serial.safe_run(command, timeout_s=timeout, check_exit_code=False)
    except Exception as e:
        return {
            "command": command,
            "stdout": "",
            "stderr": str(e),
            "exit_code": -1,
            "ok": False,
            "duration_s": 0.0,
            "error": str(e),
        }
    return {
        "command": result.command,
        "stdout": result.stdout,
        "stderr": result.stderr,
        "exit_code": result.exited,
        "ok": result.ok,
        "duration_s": result.duration_s,
    }


@tool()
def board_expect(station_id: str, pattern: str, timeout: float = 30.0) -> dict[str, Any]:
    """Wait for a literal substring pattern on the ANSI-stripped serial stream.

    Args:
        station_id: Station identifier.
        pattern: Literal substring to match.
        timeout: Maximum seconds to wait.
    """
    station = manager.get_station(station_id)
    serial = station.get("serial")
    if not serial:
        return {"matched": False, "error": "No serial transport configured"}
    if not getattr(serial, "is_connected", True) and hasattr(serial, "connect"):
        try:
            serial.connect()
        except Exception as e:
            return {"matched": False, "pattern": pattern, "error": f"Serial transport is offline: {e}"}
    try:
        matched = serial.expect(pattern, timeout_s=timeout)
    except (TransportTimeoutError, TransportError) as e:
        return {"matched": False, "pattern": pattern, "error": str(e)}
    if isinstance(matched, str):
        return {"matched": True, "output": matched, "pattern": pattern}
    return {"matched": bool(matched), "pattern": pattern}


@tool()
def board_raw_write(station_id: str, data: str) -> dict[str, Any]:
    """Send raw ASCII/UTF-8 data directly to the board's serial port.

    Args:
        station_id: Station identifier.
        data: String payload to write.
    """
    station = manager.get_station(station_id)
    serial = station.get("serial")
    if not serial or not serial.is_connected:
        return {"error": "Serial port is not open"}
    payload = data.encode("utf-8")
    serial.raw_write(payload)
    return {"success": True, "bytes_written": len(payload)}


# --- System Info & Manifest ---

@tool()
def manifest_harvest(station_id: str) -> dict[str, Any]:
    """Harvest full hardware manifest from the board (S/N, MACs, SoC, RAM, eMMC).

    Args:
        station_id: Station identifier.
    """
    station = manager.get_station(station_id)
    transport = station.get("transport")
    if not transport:
        return {"error": "No shell transport configured"}
    from pytest_mes_core.manifest import ManifestScraper

    try:
        scraper = ManifestScraper(transport)
        manifest = scraper.harvest()
        return manifest.model_dump()
    except Exception as e:
        return {"error": str(e)}


@tool()
def board_read_file(station_id: str, path: str, max_bytes: int = 65536, binary: bool = False) -> dict[str, Any]:
    """Read a file from the target board.

    Args:
        station_id: Station identifier.
        path: Absolute path on the target.
        max_bytes: Read at most this many bytes from the start of the file.
        binary: Return the bytes as a hex string (needs xxd on the target) instead of text.
    """
    station = manager.get_station(station_id)
    transport = station["transport"]
    q = shlex.quote(path)
    size_res = transport.safe_run(f"wc -c < {q}", check_exit_code=False)
    if not size_res.ok or not size_res.stdout.strip().isdigit():
        return {"path": path, "content": "", "ok": False, "error": (size_res.stderr or size_res.stdout).strip() or "cannot read file"}
    size = int(size_res.stdout.strip())
    if binary:
        cmd = f"xxd -p -l {int(max_bytes)} {q}"
    else:
        # BusyBox head lacks -c; dd bs=1 reads exactly max_bytes, also from /proc and /sys.
        cmd = f"cat {q}" if size <= max_bytes else f"dd if={q} bs=1 count={int(max_bytes)} 2>/dev/null"
    result = transport.safe_run(cmd, check_exit_code=False)
    content = "".join(result.stdout.split()) if binary else result.stdout
    out: dict[str, Any] = {
        "path": path,
        "content": content,
        "encoding": "hex" if binary else "text",
        "size_bytes": size,
        "truncated": size > max_bytes,
        "ok": result.ok,
    }
    if not result.ok:
        out["error"] = result.stderr.strip() or f"exit code {result.exited}"
    return out


@tool()
def board_write_file(station_id: str, path: str, content: str) -> dict[str, Any]:
    """Write text to a file on the target board atomically, using only the shell's printf.

    Args:
        station_id: Station identifier.
        path: Absolute path on the target.
        content: Text content to write.
    """
    station = manager.get_station(station_id)
    transport = station["transport"]
    q_tmp, q_path = shlex.quote(f"{path}.mcp_tmp"), shlex.quote(path)
    data = content.encode("utf-8")
    # Octal escapes need no base64/xxd on the target; 512 bytes = 2 KiB per line, under the serial line limit.
    chunks = ["".join(f"\\{b:03o}" for b in data[i : i + 512]) for i in range(0, len(data), 512)]
    try:
        result = transport.safe_run(f": > {q_tmp}", check_exit_code=False)
        for chunk in chunks:
            if not result.ok:
                break
            result = transport.safe_run(f"printf '{chunk}' >> {q_tmp}", check_exit_code=False)
        if result.ok:
            result = transport.safe_run(f"mv {q_tmp} {q_path} && sync", check_exit_code=False)
        if not result.ok:
            transport.safe_run(f"rm -f {q_tmp}", check_exit_code=False)
        return {"path": path, "success": result.ok, "exit_code": result.exited, "bytes": len(data)}
    except Exception as e:
        return {"path": path, "success": False, "exit_code": -1, "error": str(e)}


@tool()
def board_file_exists(station_id: str, path: str) -> dict[str, Any]:
    """Check whether a file exists on the target board.

    Args:
        station_id: Station identifier.
        path: Path to test.
    """
    station = manager.get_station(station_id)
    result = station["transport"].safe_run(f"test -e {shlex.quote(path)}", check_exit_code=False)
    return {"path": path, "exists": result.ok}


# --- Protocol Validators ---

@tool()
def validate_ethernet_link(station_id: str, interface_key: str = "primary") -> dict[str, Any]:
    """Verify physical Ethernet link state and negotiated speed.

    Args:
        station_id: Station identifier.
        interface_key: Configuration key from station TOML [ethernet.<key>].
    """
    station = manager.get_station(station_id)
    from pytest_mes_core.protocols.ethernet import EthernetValidator

    config = station["config"]
    if interface_key not in config.ethernet:
        return {"error": f"Interface key '{interface_key}' not in station ethernet config"}
    eth_cfg = config.ethernet[interface_key]
    result = EthernetValidator.setup_and_verify_link(station["transport"], eth_cfg)
    return result.model_dump()


@tool()
def validate_ethernet_throughput(station_id: str, interface_key: str = "primary") -> dict[str, Any]:
    """Measure Ethernet MAC/DMA throughput using iperf3.

    Args:
        station_id: Station identifier.
        interface_key: Configuration key from station TOML [ethernet.<key>].
    """
    station = manager.get_station(station_id)
    from pytest_mes_core.protocols.ethernet import EthernetValidator

    config = station["config"]
    if interface_key not in config.ethernet:
        return {"error": f"Interface key '{interface_key}' not in station ethernet config"}
    eth_cfg = config.ethernet[interface_key]
    if shutil.which("iperf3") is None:
        return {"passed": False, "error": "iperf3 is not installed on this host"}
    if not station["transport"].safe_run("command -v iperf3", check_exit_code=False).ok:
        return {"passed": False, "error": "iperf3 is not installed on the target image"}
    result = EthernetValidator.measure_throughput(station["transport"], eth_cfg)
    return result.model_dump()


@tool()
def validate_can_bus(
    station_id: str, can_iface: str = "can0", configure: bool = False, bitrate: int = 500000
) -> dict[str, Any]:
    """Check a CAN controller's state, bitrate and error counters (read-only by default).

    Args:
        station_id: Station identifier.
        can_iface: CAN interface name on DUT.
        configure: First take the interface down, set `bitrate` and bring it up. This interrupts
            any service using the bus (e.g. secc-dc-server).
        bitrate: CAN bitrate in bps, used only with configure=True.
    """
    station = manager.get_station(station_id)
    from pytest_mes_core.protocols.can_bus import CAN_ERROR_COUNTERS, CanTopologyValidator, read_can_health

    try:
        if configure:
            CanTopologyValidator(station["transport"]).configure_dut_interface(can_iface, bitrate=bitrate)
        health = read_can_health(station["transport"], can_iface)
    except Exception as e:
        return {"passed": False, "interface": can_iface, "error": str(e)}
    problems = [f"state {health['state']}"] if health["state"] != "ERROR-ACTIVE" else []
    problems += [f"{c}={health[c]}" for c in CAN_ERROR_COUNTERS if int(health.get(c, 0)) > 0]
    out: dict[str, Any] = {"passed": not problems, "interface": can_iface, "configured": configure, **health}
    if problems:
        out["error"] = f"{can_iface}: " + ", ".join(problems)
    return out


@tool()
def validate_i2c_bus(station_id: str, bus: int = 0) -> dict[str, Any]:
    """Scan I2C bus and return discovered device addresses.

    Args:
        station_id: Station identifier.
        bus: I2C bus number.
    """
    station = manager.get_station(station_id)
    from pytest_mes_core.protocols.i2c_bus import I2cBus

    try:
        i2c = I2cBus(station["transport"])
        devices = i2c.detect(bus)
        return {"bus": bus, "devices": [f"0x{addr:02x}" for addr in devices]}
    except Exception as e:
        return {"bus": bus, "devices": [], "error": str(e)}


@tool()
def validate_emmc_health(station_id: str, device_path: str = "") -> dict[str, Any]:
    """Interrogate eMMC EXTCSD registers for health and Pre-EOL status.

    Args:
        station_id: Station identifier.
        device_path: eMMC block device on the target; empty finds it (the card whose type is MMC).
    """
    station = manager.get_station(station_id)
    from pytest_mes_core.protocols.block_storage import BlockDeviceValidator

    if not device_path:
        # SD cards are mmcblk too: pick the whole device whose card type is MMC.
        found = station["transport"].safe_run(
            'for d in /sys/block/mmcblk?; do [ "$(cat $d/device/type 2>/dev/null)" = MMC ] && echo /dev/${d##*/}; done',
            check_exit_code=False,
        ).stdout.split()
        if len(found) != 1:
            return {"passed": False, "error": f"Cannot pick the eMMC automatically (found {found}); pass device_path."}
        device_path = found[0]
    result = BlockDeviceValidator.verify_emmc_health(station["transport"], device_path=device_path)
    return result.model_dump()


@tool()
def validate_block_throughput(
    station_id: str,
    mount_point: str = "/mnt/sdcard",
    test_file_size_mb: int = 50,
    min_write_mbps: float = 10.0,
) -> dict[str, Any]:
    """Measure true physical write throughput of a block storage device.

    Args:
        station_id: Station identifier.
        mount_point: Target mount point.
        test_file_size_mb: Size in MB to write.
        min_write_mbps: Minimum acceptable write throughput.
    """
    station = manager.get_station(station_id)
    from pytest_mes_core.protocols.block_storage import BlockDeviceValidator

    result = BlockDeviceValidator.measure_throughput(
        station["transport"],
        mount_point=mount_point,
        test_file_size_mb=test_file_size_mb,
        min_write_mbps=min_write_mbps,
    )
    return result.model_dump()


@tool()
def validate_ram(station_id: str, size_mb: int = 50, loops: int = 1) -> dict[str, Any]:
    """Stress RAM using memtester and check hardware EDAC counters.

    Args:
        station_id: Station identifier.
        size_mb: Memory size to test in MB.
        loops: Number of test iterations.
    """
    station = manager.get_station(station_id)
    from pytest_mes_core.protocols.memory import RamValidator

    if not station["transport"].safe_run("command -v memtester", check_exit_code=False).ok:
        return {"passed": False, "error": "memtester is not installed on the target image"}
    result = RamValidator.verify_ram_health(station["transport"], size_mb=size_mb, loops=loops)
    return result.model_dump()


@tool()
def validate_gpio_loopback(station_id: str, loopback_key: str = "primary") -> dict[str, Any]:
    """Verify physical signal propagation across a GPIO loopback pair.

    Args:
        station_id: Station identifier.
        loopback_key: Configuration key from [gpio_loopback.<key>].
    """
    station = manager.get_station(station_id)
    config = station["config"]
    if loopback_key not in config.gpio_loopback:
        return {"error": f"GPIO loopback key '{loopback_key}' not in station config"}
    from pytest_mes_core.protocols.gpio import GpioLoopbackValidator

    result = GpioLoopbackValidator.verify_loopback(
        station["transport"], config.gpio_loopback[loopback_key]
    )
    return result.model_dump()


# --- Hardware Buses & Sysfs ---

@tool()
def i2c_read_byte(station_id: str, bus: int, chip_addr: str, reg_addr: str) -> dict[str, Any]:
    """Read a single byte from an I2C device register.

    Args:
        station_id: Station identifier.
        bus: Bus number.
        chip_addr: Device address (e.g. '0x50').
        reg_addr: Register address (e.g. '0x00').
    """
    station = manager.get_station(station_id)
    from pytest_mes_core.protocols.i2c_bus import I2cBus

    try:
        i2c = I2cBus(station["transport"])
        val = i2c.get_byte(bus, chip_addr, reg_addr)
        return {"bus": bus, "chip": chip_addr, "reg": reg_addr, "value": f"0x{val:02x}", "int_val": val}
    except Exception as e:
        return {"bus": bus, "chip": chip_addr, "reg": reg_addr, "error": str(e)}


@tool()
def i2c_write_byte(station_id: str, bus: int, chip_addr: str, reg_addr: str, value: str) -> dict[str, Any]:
    """Write a single byte to an I2C device register.

    Args:
        station_id: Station identifier.
        bus: Bus number.
        chip_addr: Device address.
        reg_addr: Register address.
        value: Byte value to write (e.g. '0xFF').
    """
    station = manager.get_station(station_id)
    from pytest_mes_core.protocols.i2c_bus import I2cBus

    try:
        i2c = I2cBus(station["transport"])
        i2c.set_byte(bus, chip_addr, reg_addr, value)
        return {"success": True}
    except Exception as e:
        return {"success": False, "error": str(e)}


def _sysfs_path(path: str) -> str | None:
    """Normalized path if it stays under /sys/, else None (tools run as root on the DUT)."""
    norm = posixpath.normpath(path)
    return norm if norm.startswith("/sys/") else None


@tool()
def sysfs_read(station_id: str, path: str) -> dict[str, Any]:
    """Read a sysfs attribute on the board.

    Args:
        station_id: Station identifier.
        path: Path in /sys/.
    """
    sys_path = _sysfs_path(path)
    if sys_path is None:
        return {"path": path, "error": "path must be under /sys/"}
    station = manager.get_station(station_id)
    result = station["transport"].safe_run(f"cat {shlex.quote(sys_path)}", check_exit_code=False)
    return {"path": path, "value": result.stdout.strip(), "ok": result.ok}


@tool()
def sysfs_write(station_id: str, path: str, value: str) -> dict[str, Any]:
    """Write a sysfs attribute on the board.

    Args:
        station_id: Station identifier.
        path: Path in /sys/.
        value: Value to write.
    """
    sys_path = _sysfs_path(path)
    if sys_path is None:
        return {"path": path, "value": value, "success": False, "error": "path must be under /sys/"}
    station = manager.get_station(station_id)
    escaped_val = value.replace("'", "'\"'\"'")
    try:
        result = station["transport"].safe_run(
            f"echo '{escaped_val}' > {shlex.quote(sys_path)}", check_exit_code=False
        )
        out = {"path": path, "value": value, "success": result.ok}
        if not result.ok and result.stderr.strip():
            out["error"] = result.stderr.strip()
        return out
    except Exception as e:
        return {"path": path, "value": value, "success": False, "error": str(e)}


# --- Power Supply Control ---

@tool()
def psu_enable_output(station_id: str) -> dict[str, Any]:
    """Enable power supply output."""
    station = manager.get_station(station_id)
    psu = station.get("psu")
    if not psu:
        return {"success": False, "error": "No PSU configured"}
    try:
        psu.enable_output()
        return {"success": True}
    except Exception as e:
        return {"success": False, "error": str(e)}


@tool()
def psu_disable_output(station_id: str) -> dict[str, Any]:
    """Disable power supply output."""
    station = manager.get_station(station_id)
    psu = station.get("psu")
    if not psu:
        return {"success": False, "error": "No PSU configured"}
    try:
        psu.disable_output()
        return {"success": True}
    except Exception as e:
        return {"success": False, "error": str(e)}


PSU_LIMIT_MARGIN = 1.10  # allowed headroom above the station's configured operating point


def _psu_cap(station: dict[str, Any], kind: str) -> float | None:
    """Highest safe setpoint from the station TOML: the PSU default, or the FSM target voltage."""
    config = station["config"]
    psu_cfg = getattr(config, "psu_hardware", None)
    values = [getattr(psu_cfg, f"default_{kind}", None)]
    if kind == "voltage" and getattr(config, "state_machine", None) is not None:
        values.append(getattr(config.state_machine, "target_voltage", None))
    configured = [float(v) for v in values if isinstance(v, (int, float)) and v > 0]
    return max(configured) * PSU_LIMIT_MARGIN if configured else None


def _psu_refusal(station: dict[str, Any], kind: str, value: float, force: bool) -> str | None:
    unit = "V" if kind == "voltage" else "A"
    if value < 0:
        return f"Negative {kind} {value}{unit} rejected."
    cap = _psu_cap(station, kind)
    if force:
        return None
    if cap is None:
        return f"No default_{kind} in [psu_hardware]: cannot check {value}{unit} is safe. Pass force=True to set it anyway."
    if value > cap:
        return (
            f"{value}{unit} exceeds the station limit {cap:.2f}{unit} (configured value + 10 %). "
            "Pass force=True only if this board is rated for it."
        )
    return None


@tool()
def psu_set_voltage(station_id: str, voltage: float, force: bool = False) -> dict[str, Any]:
    """Set power supply target voltage, capped at the station's configured voltage + 10 %.

    Args:
        station_id: Station identifier.
        voltage: Volts.
        force: Allow a value above the cap (the board must be rated for it).
    """
    station = manager.get_station(station_id)
    psu = station.get("psu")
    if not psu:
        return {"success": False, "error": "No PSU configured"}
    refusal = _psu_refusal(station, "voltage", voltage, force)
    if refusal:
        return {"success": False, "error": refusal}
    try:
        psu.set_voltage(voltage)
        return {"success": True, "voltage_v": voltage}
    except Exception as e:
        return {"success": False, "error": str(e)}


@tool()
def psu_set_current_limit(station_id: str, current: float, force: bool = False) -> dict[str, Any]:
    """Set power supply current limit, capped at the station's configured current + 10 %.

    Args:
        station_id: Station identifier.
        current: Amps.
        force: Allow a value above the cap (removes over-current protection for the board).
    """
    station = manager.get_station(station_id)
    psu = station.get("psu")
    if not psu:
        return {"success": False, "error": "No PSU configured"}
    refusal = _psu_refusal(station, "current", current, force)
    if refusal:
        return {"success": False, "error": refusal}
    try:
        if hasattr(psu, "set_current_limit"):
            psu.set_current_limit(current)
        elif hasattr(psu, "set_current"):
            psu.set_current(current)
        return {"success": True, "current_a": current}
    except Exception as e:
        return {"success": False, "error": str(e)}


@tool()
def psu_measure(station_id: str) -> dict[str, Any]:
    """Measure actual voltage and current (and power/temperature if supported) from power supply."""
    station = manager.get_station(station_id)
    psu = station.get("psu")
    if not psu:
        return {"success": False, "error": "No PSU configured"}
    try:
        # Read full telemetry in one serial transaction on FNIRSI DPS150.
        if type(psu).__name__ == "DPS150" and hasattr(psu, "read_state"):
            state = psu.read_state()
            if not isinstance(state, dict):
                return {"success": False, "error": "Failed to read state from power supply"}
            return {
                "success": True,
                "voltage_v": state["output_voltage"],
                "current_a": state["output_current"],
                "power_w": state["output_power"],
                "temperature_c": state["temperature"],
                "input_voltage_v": state["input_voltage"],
            }

        res = {
            "success": True,
            "voltage_v": psu.measure_voltage(),
            "current_a": psu.measure_current(),
        }
        if hasattr(psu, "read_power"):
            try:
                res["power_w"] = psu.read_power()
            except Exception:
                pass
        if hasattr(psu, "read_temperature"):
            try:
                res["temperature_c"] = psu.read_temperature()
            except Exception:
                pass
        if hasattr(psu, "read_input_voltage"):
            try:
                res["input_voltage_v"] = psu.read_input_voltage()
            except Exception:
                pass
        return res
    except Exception as e:
        return {"success": False, "error": str(e)}


# --- Provisioning & Flashing ---

def _get_or_init_sd_mux(station: dict[str, Any], mux_key: str) -> tuple[Any, str | None]:
    sd_muxes = station.get("sd_muxes") or {}
    sd_mux = sd_muxes.get(mux_key)
    config = station["config"]
    cfg_muxes = getattr(config, "usb_sd_mux", None)
    if (
        sd_mux is None
        and mux_key == "factory_media"
        and station.get("sd_mux") is not None
        and (
            not cfg_muxes
            or not isinstance(cfg_muxes, dict)
            or "factory_media" in cfg_muxes
        )
    ):
        sd_mux = station["sd_mux"]
    if sd_mux is None:
        if not isinstance(cfg_muxes, dict) or mux_key not in cfg_muxes:
            return None, f"No usb_sd_mux found with key '{mux_key}' in station config"
        from pytest_mes_core.host_adapters.sd_mux import HostUsbSdMuxAdapter

        sd_mux = HostUsbSdMuxAdapter(cfg_muxes[mux_key])
        sd_muxes[mux_key] = sd_mux
        station["sd_muxes"] = sd_muxes
        if mux_key == "factory_media" and not station.get("sd_mux"):
            station["sd_mux"] = sd_mux
    return sd_mux, None


_SAFE_MOUNT_PREFIXES: tuple[str, ...] = ("/run/media/", "/media/")


def _stage_tezi_payload_to_sd_mux(sd_mux: Any, tarball_path: Path) -> dict[str, Any]:
    """Switch SD-Mux to host, stage TEZI payload tarball onto partition 1, and return to DUT."""
    with sd_mux:
        dev = sd_mux.cfg.resolved_block_device
        partition = f"{dev}p1" if re.search(r"(mmcblk|nvme)\d+$", dev) else f"{dev}1"
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not Path(partition).exists():
            time.sleep(0.25)
        if not Path(partition).exists():
            raise FileNotFoundError(f"SD-Mux partition not found: {partition}")

        subprocess.run(["udevadm", "settle", "--timeout=5"], check=False, capture_output=True)
        fstype = ""
        info_deadline = time.monotonic() + 5.0
        while time.monotonic() < info_deadline:
            info_res = subprocess.run(
                ["udisksctl", "info", "-b", partition],
                check=False,
                capture_output=True,
                text=True,
            )
            id_type_match = re.search(r"^\s*IdType:\s*(\S+)", info_res.stdout, re.MULTILINE)
            if id_type_match:
                fstype = id_type_match.group(1).strip().lower()
            try:
                fstype_res = subprocess.run(
                    ["lsblk", "-no", "FSTYPE", partition],
                    capture_output=True,
                    text=True,
                    check=True,
                )
                lsblk_fs = fstype_res.stdout.strip().lower()
                if lsblk_fs:
                    fstype = lsblk_fs
            except subprocess.CalledProcessError:
                pass
            if info_res.returncode == 0 and fstype:
                break
            time.sleep(0.25)

        if fstype != "vfat":
            subprocess.run(["udisksctl", "unmount", "-b", partition], capture_output=True)
            dev_name = Path(partition).name
            object_path = f"/org/freedesktop/UDisks2/block_devices/{dev_name}"
            fmt_res = subprocess.run(
                [
                    "gdbus",
                    "call",
                    "--system",
                    "--dest",
                    "org.freedesktop.UDisks2",
                    "--object-path",
                    object_path,
                    "--method",
                    "org.freedesktop.UDisks2.Block.Format",
                    "vfat",
                    '{"label": <"WORK">}',
                ],
                capture_output=True,
                text=True,
            )
            if fmt_res.returncode != 0:
                raise RuntimeError(f"Failed to format {partition} as vfat: {fmt_res.stderr.strip()}")
            time.sleep(2.0)

        mnt_res = subprocess.run(["udisksctl", "mount", "-b", partition], capture_output=True, text=True)
        output_to_parse = f"{mnt_res.stdout} {mnt_res.stderr}"
        match = re.search(r"\bMounted\s+\S+\s+at\s+(\S+?)\.?\s*$", output_to_parse, re.MULTILINE)
        if match:
            mount_point = match.group(1).strip()
        else:
            findmnt_res = subprocess.run(
                ["findmnt", "-n", "-o", "TARGET", partition],
                capture_output=True,
                text=True,
            )
            if findmnt_res.stdout.strip():
                mount_point = findmnt_res.stdout.strip().splitlines()[0]
            else:
                raise RuntimeError(f"Could not determine mount point for {partition}")

        if not any(mount_point.startswith(p) for p in _SAFE_MOUNT_PREFIXES):
            raise RuntimeError(f"Refusing to operate outside removable media prefixes: {mount_point}")

        mount_path = Path(mount_point)
        try:
            import shutil

            stamp_file = mount_path / ".mes_image_stamp"
            tarball_stat = tarball_path.stat()
            current_fingerprint = f"{tarball_stat.st_mtime_ns}:{tarball_stat.st_size}"
            existing_fingerprint = ""
            if stamp_file.exists():
                try:
                    existing_fingerprint = stamp_file.read_text(encoding="utf-8").strip()
                except Exception:
                    pass

            cached = existing_fingerprint == current_fingerprint
            if not cached:
                for child in mount_path.iterdir():
                    if child.name == "lost+found":
                        continue
                    try:
                        if child.is_dir():
                            shutil.rmtree(child)
                        else:
                            child.unlink()
                    except PermissionError as e:
                        logger.warning("Skipping purge on SD-Mux entry", path=str(child), error=str(e))

                subprocess.run(
                    ["tar", "xf", str(tarball_path), "-C", str(mount_path), "--strip-components=1"],
                    check=True,
                )
                stamp_file.write_text(current_fingerprint + "\n", encoding="utf-8")

            for legacy_name in ("devserial.txt", "factory_devserial.txt"):
                (mount_path / legacy_name).unlink(missing_ok=True)
            subprocess.run(["sync"], check=True)
            return {"partition": partition, "tarball": str(tarball_path), "cached": cached}
        finally:
            subprocess.run(["udisksctl", "unmount", "-b", partition], check=False, capture_output=True)


def _flash_tezi_via_usb_ncm_http(
    tarball_path: Path,
    serial: Any,
    fsm: Any,
    timeout_s: int,
    bind_ip: str = "192.168.11.2",
) -> bool:
    """Serve an unpacked TEZI feed over USB NCM HTTP and trigger tezictl feed-add install."""
    if serial is None:
        return False
    with tempfile.TemporaryDirectory(prefix="mes_tezi_feed_") as tmpdir_str:
        feed_dir = Path(tmpdir_str)
        teziimage_dir = feed_dir / "teziimage"
        teziimage_dir.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["tar", "xf", str(tarball_path), "-C", str(teziimage_dir), "--strip-components=1"],
            check=True,
        )

        image_json_path = teziimage_dir / "image.json"
        if image_json_path.exists():
            img_data = json.loads(image_json_path.read_text(encoding="utf-8"))
            if not img_data.get("autoinstall"):
                img_data["autoinstall"] = True
                image_json_path.write_text(json.dumps(img_data, indent=4), encoding="utf-8")

        (feed_dir / "image_list.json").write_text(
            json.dumps({"config_format": 1, "images": ["teziimage/image.json"]}, indent=2) + "\n",
            encoding="utf-8",
        )

        class _QuietFeedHandler(SimpleHTTPRequestHandler):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(*args, directory=str(feed_dir), **kwargs)

            def log_message(self, format: str, *args: Any) -> None:
                return

        httpd: ThreadingHTTPServer | None = None
        bind_deadline = time.monotonic() + 20.0
        last_err: Exception | None = None
        while time.monotonic() < bind_deadline:
            try:
                httpd = ThreadingHTTPServer((bind_ip, 0), _QuietFeedHandler)
                break
            except OSError as e:
                last_err = e
                time.sleep(0.5)
        if httpd is None:
            raise RuntimeError(f"Failed to bind USB NCM TEZI HTTP server on {bind_ip}: {last_err}")

        port = httpd.server_address[1]
        srv_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        srv_thread.start()
        try:
            if not getattr(serial, "is_connected", True) and hasattr(serial, "connect"):
                serial.connect()
            serial.write_line(
                f"tail -n 0 -f /var/volatile/tezi.log & /usr/bin/tezictl feed-add http://{bind_ip}:{port}/image_list.json"
            )
            serial.expect(
                "Flushing buffers and forcefully rebooting...",
                timeout_s=min(int(timeout_s), 300),
            )
            if fsm is not None and hasattr(fsm, "machine"):
                from pytest_mes_core.state_machine import DutState

                fsm.machine.set_state(DutState.ENERGIZED)
            return True
        finally:
            httpd.shutdown()
            httpd.server_close()
            srv_thread.join(timeout=2.0)


@tool()
def sd_mux_set_mode(station_id: str, mode: str, mux_key: str = "factory_media") -> dict[str, Any]:
    """Switch SD-Mux multiplexer routing to 'host', 'dut', or 'off'.

    Args:
        station_id: Station identifier.
        mode: Target state ('host', 'dut', or 'off').
        mux_key: SD-Mux identifier in station config (default: 'factory_media').
    """
    station = manager.get_station(station_id)
    sd_mux, err = _get_or_init_sd_mux(station, mux_key)
    if err is not None:
        return {"error": err}

    from pytest_mes_core.host_adapters.mutex import hardware_mutex

    try:
        # Same lock as HostUsbSdMuxAdapter.__enter__, so this never flips the card during a pytest image write.
        with hardware_mutex(f"sdmux_{sd_mux.cfg.serial_id}", timeout_s=sd_mux.mutex_timeout_s):
            sd_mux._set_mux_state(mode)
        return {"status": "ok", "mode": mode, "device": sd_mux.device_path}
    except Exception as e:
        return {"error": str(e)}


@tool()
def flash_tezi(
    station_id: str,
    image_path: str = "",
    tezi_key: str = "os_ram_loader",
    image_mode: str = "",
    payload_uri: str = "",
    mux_key: str = "factory_media",
    stage_sd_mux: bool | None = None,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Flash board via NXP UUU / TI DFU + Toradex Easy Installer.

    WARNING: Destructive operation.

    Args:
        station_id: Station identifier.
        image_path: Path to TEZI recovery directory, TEZI tarball, or [image_profiles.<mode>] name.
        tezi_key: Key in tezi_provisioning config (defaults to 'os_ram_loader').
        image_mode: Optional [image_profiles.<mode>] profile to apply before flashing.
        payload_uri: Optional TEZI image tarball path or URL override.
        mux_key: SD-Mux identifier in station config (default: 'factory_media').
        stage_sd_mux: Stage TEZI payload tarball onto SD-Mux when true/auto.
    """
    station = manager.get_station(station_id)
    config = station["config"]
    if not isinstance(getattr(config, "tezi_provisioning", None), dict) or tezi_key not in config.tezi_provisioning:
        return {"error": f"Tezi key '{tezi_key}' not in station config"}

    config_profiles = getattr(config, "image_profiles", None)
    selected_mode = image_mode
    effective_image_path = image_path
    if not selected_mode and effective_image_path and isinstance(config_profiles, dict):
        if effective_image_path in config_profiles and not Path(effective_image_path).is_dir():
            selected_mode = effective_image_path
            effective_image_path = ""

    if selected_mode:
        from pytest_mes_core.plugins.core_config import apply_image_profile

        try:
            apply_image_profile(config, image_mode=selected_mode)
            station["image_mode"] = selected_mode
        except Exception as e:
            return {"success": False, "error": str(e)}

    tezi_cfg = config.tezi_provisioning[tezi_key]
    effective_payload_uri: Any = payload_uri or getattr(tezi_cfg, "payload_uri", "")
    if effective_image_path and not Path(effective_image_path).is_dir() and (
        effective_image_path.endswith((".tar", ".tar.xz", ".tar.gz", ".tgz"))
        or Path(effective_image_path).is_file()
    ):
        if not payload_uri:
            effective_payload_uri = effective_image_path
        effective_image_path = ""

    target_path = Path(effective_image_path) if effective_image_path else Path(tezi_cfg.tezi_folder_path)

    tarball_path: Path | None = None
    if isinstance(effective_payload_uri, str) and effective_payload_uri.strip():
        from pytest_mes_core.provisioning.secure_fetch import SecureAssetFetcher

        try:
            expected_sha = getattr(tezi_cfg, "payload_sha256", None)
            if not isinstance(expected_sha, str):
                expected_sha = None
            tarball_path = SecureAssetFetcher.resolve_payload(
                uri=effective_payload_uri,
                expected_sha256=expected_sha,
            )
        except Exception as e:
            return {"success": False, "error": str(e)}

    from pytest_mes_core.config.base import StateMachineConfig
    from pytest_mes_core.provisioning.base import ProvisioningError
    from pytest_mes_core.provisioning.tezi_uuu import UuuTeziProvisioner
    from pytest_mes_core.state_machine import DutState
    from pytest_mes_core.transports.base import TransportTimeoutError
    from pytest_mes_core.transports.failover import FailoverTransport

    fsm = station.get("fsm")
    serial = station.get("serial")
    is_real_fsm = fsm is not None and isinstance(getattr(fsm, "cfg", None), StateMachineConfig)

    sd_mux, _ = _get_or_init_sd_mux(station, mux_key)
    should_stage_sd_mux = stage_sd_mux is True or (
        stage_sd_mux is None
        and sd_mux is not None
        and isinstance(getattr(getattr(sd_mux, "cfg", None), "host_block_device", None), str)
        and tarball_path is not None
    )

    staged_sd_info: dict[str, Any] | None = None
    sd_staging_failed = False
    if should_stage_sd_mux:
        if sd_mux is None or tarball_path is None:
            return {"success": False, "error": "SD-Mux or TEZI tarball is not available for staging"}
        if fsm is not None and is_real_fsm and getattr(fsm, "state", None) != DutState.POWER_OFF:
            fsm.power_off()
        try:
            _progress(ctx, 1, 4, "Staging the TEZI image onto the SD-Mux card")
            staged_sd_info = _stage_tezi_payload_to_sd_mux(sd_mux, tarball_path)
        except Exception as e:
            if stage_sd_mux is True:
                return {"success": False, "error": f"Failed staging TEZI payload to SD-Mux: {e}"}
            sd_staging_failed = True
            logger.warning(
                "SD-Mux staging failed; disabling SD-Mux before recovery for USB NCM HTTP fallback",
                error=str(e),
            )

    recovery_timeout = getattr(tezi_cfg, "usb_recovery_timeout_s", getattr(tezi_cfg, "recovery_timeout_s", 60))
    flash_timeout = getattr(tezi_cfg, "flash_timeout_s", 720)
    provisioner = UuuTeziProvisioner(
        wait_for_recovery_s=recovery_timeout,
        flash_timeout_s=flash_timeout,
    )

    watchdog = station.get("watchdog") or (getattr(serial, "watchdog", None) if serial is not None else None)
    was_muted = getattr(watchdog, "_muted", False) if watchdog is not None else False
    if watchdog is not None and hasattr(watchdog, "mute") and not was_muted:
        watchdog.mute()

    method = "uuu_sd"
    try:
        _progress(ctx, 2, 4, "Putting the board into USB recovery")
        if fsm is not None and is_real_fsm:
            state_name = fsm.state.name if hasattr(fsm.state, "name") else str(fsm.state)
            if state_name != "RECOVERY" and not provisioner._is_device_in_recovery():
                fsm.boot_to_recovery()

        if sd_staging_failed and sd_mux is not None:
            from pytest_mes_core.host_adapters.mutex import hardware_mutex

            with hardware_mutex(f"sdmux_{sd_mux.cfg.serial_id}", timeout_s=sd_mux.mutex_timeout_s):
                sd_mux._set_mux_state("off")

        try:
            _progress(ctx, 3, 4, "Installing with Toradex Easy Installer")
            success = provisioner.provision(
                image_path=target_path,
                serial_client=serial,
                success_prompt="Flushing buffers and forcefully rebooting...",
                fsm=fsm,
            )
        except ProvisioningError as e:
            err_msg = str(e)
            if "No removable media detected" in err_msg and tarball_path is not None and serial is not None:
                logger.info("SD-Mux media undetected by target; falling back to USB NCM HTTP feed")
                _progress(ctx, 3, 4, "Installer did not see the SD card: feeding the image over USB network")
                method = "usb_ncm_http"
                success = _flash_tezi_via_usb_ncm_http(
                    tarball_path=tarball_path,
                    serial=serial,
                    fsm=fsm,
                    timeout_s=flash_timeout,
                )
            elif (
                "Timeout waiting for USB Recovery mode" in err_msg
                and staged_sd_info is not None
                and is_real_fsm
                and fsm is not None
                and serial is not None
                and sd_mux is not None
            ):
                logger.warning("USB recovery timed out after SD staging; falling back to U-Boot SD boot")
                _progress(ctx, 3, 4, "USB recovery timed out: installing from the SD card via U-Boot")
                method = "uboot_sd"
                fsm.recovery_strategy.release_recovery(fsm)
                fsm.power_off()
                sd_mux._set_mux_state("dut")
                time.sleep(1.0)
                fsm.energize()
                serial.disconnect()
                serial.connect()
                prompt_pattern = getattr(fsm.cfg, "bootloader_prompt", "Verdin").strip("#").strip()
                uboot_reached = False
                for _ in range(50):
                    serial.raw_write(b"\n")
                    try:
                        serial.expect(prompt_pattern, timeout_s=0.2, active_redraw=False)
                        uboot_reached = True
                        break
                    except TransportTimeoutError:
                        time.sleep(0.1)
                if not uboot_reached:
                    return {"success": False, "error": f"Timed out waiting for U-Boot prompt pattern {prompt_pattern!r}"}
                serial.write_line("run bootcmd_mmc1")
                serial.expect("Flushing buffers and forcefully rebooting...", timeout_s=flash_timeout)
                fsm.machine.set_state(DutState.ENERGIZED)
                success = True
            else:
                return {"success": False, "error": err_msg}

        _progress(ctx, 4, 4, "Flash finished" if success else "Flash failed")
        out: dict[str, Any] = {"success": bool(success), "method": method}
        if selected_mode:
            out["image_mode"] = selected_mode
        if staged_sd_info is not None:
            out["staged_sd_mux"] = staged_sd_info
        return out
    except Exception as e:
        return {"success": False, "error": str(e)}
    finally:
        if watchdog is not None and hasattr(watchdog, "unmute") and not was_muted:
            watchdog.unmute()
        if serial is not None and not getattr(serial, "is_connected", True) and hasattr(serial, "connect"):
            try:
                serial.connect()
            except Exception:
                pass
        transport = station.get("transport")
        ssh = station.get("ssh")
        if isinstance(transport, FailoverTransport) and (ssh is None or not getattr(ssh, "is_connected", False)):
            transport.is_failed_over = True


@tool()
def flash_microchip(
    station_id: str,
    target_key: str = "pic18_coprocessor",
    firmware_path: str = "",
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Flash Microchip PIC firmware via IPECMD or pk2cmd using [microchip_targets.<key>].

    WARNING: Destructive operation.
    """
    station = manager.get_station(station_id)
    config = station["config"]
    microchip_targets = getattr(config, "microchip_targets", None)
    if not isinstance(microchip_targets, dict) or target_key not in microchip_targets:
        return {"success": False, "error": f"Microchip target '{target_key}' not in station config"}

    cfg = microchip_targets[target_key]
    if not getattr(cfg, "enabled", True):
        return {"success": False, "error": f"Microchip target '{target_key}' is disabled"}

    fw_path = Path(firmware_path) if firmware_path else Path(cfg.firmware_path)
    if not fw_path.exists():
        return {"success": False, "error": f"Firmware file not found: {fw_path}"}

    fsm = station.get("fsm")
    if fsm is not None:
        fsm.power_off()

    from pytest_mes_core.host_adapters.microchip import HostPickitAdapter
    from pytest_mes_core.provisioning.microchip import MicrochipIpeProvisioner
    from pytest_mes_core.provisioning.pk2cmd import Pk2cmdProvisioner

    try:
        pickit = HostPickitAdapter(tool_serial=cfg.tool_serial, mutex_timeout_s=cfg.mutex_timeout_s)
        provisioner: MicrochipIpeProvisioner | Pk2cmdProvisioner
        if cfg.flasher == "pk2cmd":
            provisioner = Pk2cmdProvisioner(
                pickit_adapter=pickit,
                pk2cmd_path=cfg.pk2cmd_path,
                device=cfg.device,
                timeout_s=cfg.flash_timeout_s,
                extra_flags=cfg.extra_flags,
            )
        else:
            provisioner = MicrochipIpeProvisioner(
                pickit_adapter=pickit,
                ipecmd_path=cfg.ipecmd_path,
                device=cfg.device,
                timeout_s=cfg.flash_timeout_s,
                extra_flags=cfg.extra_flags,
            )

        _progress(ctx, 0, 1, f"Flashing {fw_path.name} with {cfg.flasher}")
        with pickit.lock_usb_bus():
            success = provisioner.provision(fw_path)
        _progress(ctx, 1, 1, "Flash finished" if success else "Flash failed")
        return {
            "success": bool(success),
            "target_key": target_key,
            "flasher": cfg.flasher,
            "device": cfg.device,
            "firmware_path": str(fw_path),
        }
    except Exception as e:
        return {"success": False, "target_key": target_key, "flasher": cfg.flasher, "error": str(e)}


@tool()
def pytest_run(
    station_id: str,
    tests: list[str] | None = None,
    image_mode: str = "",
    operator_id: str = "MCP-AGENT",
    timeout_s: float = 3600.0,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Run the station's real pytest suite and return its verdict.

    Disconnects the station first (the DUT is powered off), because pytest needs the same serial
    ports, SSH links and PSU. Call station_connect again afterwards to keep working with MCP tools.

    Args:
        station_id: Station identifier.
        tests: Test files or node ids; default is the folder holding the station TOML.
        image_mode: [image_profiles.<mode>]; default is the mode the station was connected with.
        operator_id: Written to the telemetry records.
        timeout_s: Kill the run after this many seconds.
    """
    import xml.etree.ElementTree as ET

    from pytest_mes_core.utils.process import LiveProcess, ProcessTimeoutError

    station = manager.get_station(station_id)
    config_path = Path(station["config_path"]).resolve()
    targets = tests or [str(config_path.parent)]
    bad = [t for t in [*targets, operator_id, image_mode] if t.startswith("-") or "\x00" in t]
    if bad:
        return {"passed": False, "error": f"Options are not accepted here, only test paths: {bad}"}
    mode = image_mode or station.get("image_mode") or ""

    manager.disconnect(station_id)
    junit = Path(tempfile.mkdtemp(prefix="mes_pytest_run_")) / "junit.xml"
    cmd = [
        sys.executable, "-m", "pytest", *targets, "-p", "mes_core", "-p", "no:cacheprovider",
        f"--operator-id={operator_id}", f"--env-config={config_path}", f"--junitxml={junit}", "-rfEs",
    ]
    if mode:
        cmd.append(f"--image-mode={mode}")
    _progress(ctx, 0, 1, f"Running pytest on {', '.join(targets)}")
    t0 = time.time()
    try:
        proc = LiveProcess(cmd, timeout_s, logger, cwd=config_path.parent).execute()
    except ProcessTimeoutError:
        return {"passed": False, "station_disconnected": True, "error": f"pytest did not finish within {timeout_s}s and was killed"}
    _progress(ctx, 1, 1, "pytest finished")

    counts = {"tests": 0, "failures": 0, "errors": 0, "skipped": 0}
    failed: list[str] = []
    if junit.exists():
        for suite in ET.parse(junit).getroot().iter("testsuite"):
            for key in counts:
                counts[key] += int(suite.get(key, 0))
        for case in ET.parse(junit).getroot().iter("testcase"):
            problem = case.find("failure")
            if problem is None:
                problem = case.find("error")
            if problem is not None:
                failed.append(f"{case.get('classname')}::{case.get('name')}: {(problem.get('message') or '')[:300]}")
    # The plugin logs this when a run is incomplete (skips, deselection, missing modules): never a PASS.
    incomplete = "session_incomplete_not_certified" in proc.stdout
    reports_dir = config_path.parent / str(getattr(station["config"].telemetry, "log_directory", "") or "artifacts") / "html_reports"
    reports = sorted(str(p) for p in reports_dir.glob("*/*.html") if p.stat().st_mtime >= t0) if reports_dir.exists() else []
    return {
        "passed": proc.returncode == 0 and not incomplete,
        "exit_code": proc.returncode,
        "incomplete": incomplete,
        **counts,
        "failed_tests": failed,
        "reports": reports,
        "duration_s": proc.duration_s,
        "output": proc.stdout,
        "station_disconnected": True,
    }


@tool()
def flash_mcu(station_id: str, firmware_path: str, base_address: int = 0x08000000) -> dict[str, Any]:
    """Flash MCU firmware via probe-rs, pyOCD, or OpenOCD.

    WARNING: Destructive operation.
    """
    station = manager.get_station(station_id)
    from pytest_mes_core.provisioning.mcu_flasher import McuProvisioner

    # swd transport can be attached to station
    swd = station.get("swd") or station.get("mcu_probe")
    if not swd:
        return {"error": "No MCU debug probe (SWD) transport configured for station"}
    try:
        provisioner = McuProvisioner(swd)
        success = provisioner.flash_firmware(Path(firmware_path), base_address=base_address)
        return {"success": success}
    except Exception as e:
        return {"success": False, "error": str(e)}


# --- U-Boot ---

@tool()
def uboot_env_get(station_id: str, variable: str) -> dict[str, Any]:
    """Read a U-Boot environment variable."""
    station = manager.get_station(station_id)
    from pytest_mes_core.protocols.boot_env import UBootShell

    serial = station.get("serial")
    if not serial:
        return {"error": "No serial transport available for U-Boot"}
    try:
        uboot = UBootShell(serial)
        val = uboot.get_var(variable)
        return {"variable": variable, "value": val}
    except Exception as e:
        return {"variable": variable, "error": str(e)}


@tool()
def uboot_env_set(station_id: str, variable: str, value: str) -> dict[str, Any]:
    """Set a U-Boot environment variable."""
    station = manager.get_station(station_id)
    from pytest_mes_core.protocols.boot_env import UBootShell

    serial = station.get("serial")
    if not serial:
        return {"error": "No serial transport available for U-Boot"}
    try:
        uboot = UBootShell(serial)
        uboot.set_var(variable, value)
        return {"success": True, "variable": variable, "value": value}
    except Exception as e:
        return {"success": False, "variable": variable, "error": str(e)}


@tool()
def uboot_save_env(station_id: str) -> dict[str, Any]:
    """Commit U-Boot RAM environment to persistent flash."""
    station = manager.get_station(station_id)
    from pytest_mes_core.protocols.boot_env import UBootShell

    serial = station.get("serial")
    if not serial:
        return {"error": "No serial transport available for U-Boot"}
    try:
        uboot = UBootShell(serial)
        uboot.save_env()
        return {"success": True}
    except Exception as e:
        return {"success": False, "error": str(e)}


@tool()
def uboot_ping(station_id: str, ip: str) -> dict[str, Any]:
    """Execute ping from U-Boot network stack."""
    station = manager.get_station(station_id)
    from pytest_mes_core.protocols.boot_env import UBootShell

    serial = station.get("serial")
    if not serial:
        return {"error": "No serial transport available for U-Boot"}
    try:
        uboot = UBootShell(serial)
        alive = uboot.ping(ip)
        return {"ip": ip, "is_alive": alive}
    except Exception as e:
        return {"ip": ip, "is_alive": False, "error": str(e)}


# --- Kernel Debug & Watchdog ---

@tool()
def kernel_dmesg(station_id: str, filter_pattern: str = "", lines: int = 50) -> dict[str, Any]:
    """Get kernel log (dmesg) with optional grep filter."""
    station = manager.get_station(station_id)
    lines = max(1, int(lines))
    cmd = "dmesg"
    if filter_pattern:
        cmd += f" | grep -iE -- {shlex.quote(filter_pattern)}"
    cmd += f" | tail -n {lines}"
    try:
        result = station["transport"].safe_run(cmd, check_exit_code=False)
        return {"output": result.stdout, "filter": filter_pattern}
    except Exception as e:
        return {"output": "", "filter": filter_pattern, "error": str(e)}


@tool()
def kernel_config_check(station_id: str, config_name: str) -> dict[str, Any]:
    """Check running kernel CONFIG_* setting in /proc/config.gz."""
    station = manager.get_station(station_id)
    cmd = f"zcat /proc/config.gz | grep -w -- {shlex.quote(config_name)}"
    try:
        result = station["transport"].safe_run(cmd, check_exit_code=False)
        return {"config": config_name, "value": result.stdout.strip(), "present": result.ok}
    except Exception as e:
        return {"config": config_name, "value": "", "present": False, "error": str(e)}


@tool()
def device_tree_read(station_id: str, path: str) -> dict[str, Any]:
    """Read a device tree property from /proc/device-tree."""
    if ".." in Path(path).parts:
        return {"path": path, "value": None, "error": "Invalid device tree path"}
    station = manager.get_station(station_id)
    rel = path.lstrip("/")
    for base in ["/proc/device-tree", "/sys/firmware/devicetree/base"]:
        target = shlex.quote(f"{base}/{rel}")
        result = station["transport"].safe_run(f"cat {target}", check_exit_code=False)
        if result.ok:
            return {"path": path, "value": result.stdout.strip().rstrip("\x00")}
    return {"path": path, "value": None, "error": "Property not found"}


@tool(locked=False)
def watchdog_status(station_id: str) -> dict[str, Any]:
    """Check UART kernel watchdog panic detection state."""
    station = manager.get_station(station_id)
    wd = station.get("watchdog")
    if not wd:
        return {"active": False, "error": "No watchdog configured"}
    return {
        "active": True,
        "is_panicked": wd.is_panicked(),
        "is_muted": getattr(wd, "_muted", False),
    }


# --- Resources ---

@mcp.resource("stations://list")
def resource_stations_list() -> str:
    """List all active stations with their FSM state."""
    return json.dumps(manager.list_stations(), indent=2)


@mcp.resource("station://{station_id}/state")
def resource_station_state(station_id: str) -> str:
    """Current FSM state for a station."""
    station = manager.get_station(station_id)
    fsm = station.get("fsm")
    state_name = "NO_FSM"
    if fsm is not None:
        state_name = fsm.state.name if hasattr(fsm.state, "name") else str(fsm.state)
    return json.dumps({"state": state_name}, indent=2)


@mcp.resource("station://{station_id}/config")
def resource_station_config(station_id: str) -> str:
    """Station configuration dictionary."""
    station = manager.get_station(station_id)
    return json.dumps(station["config"].model_dump(mode="json"), indent=2, default=str)


# --- Prompts ---

@mcp.prompt()
def board_health_check(station_id: str) -> str:
    """Comprehensive non-destructive board health check."""
    return f"""Perform a comprehensive health check on station '{station_id}':

1. Check physical state: fsm_state(station_id="{station_id}")
2. Boot to Linux if needed: fsm_boot_to_os(station_id="{station_id}")
3. Harvest hardware manifest: manifest_harvest(station_id="{station_id}")
4. Check kernel version: board_run(station_id="{station_id}", command="uname -r")
5. Check network link: validate_ethernet_link(station_id="{station_id}")
6. Interrogate eMMC health: validate_emmc_health(station_id="{station_id}")
7. Scan I2C buses: validate_i2c_bus(station_id="{station_id}", bus=0)
8. Check watchdog state: watchdog_status(station_id="{station_id}")
9. Check kernel dmesg for warnings: kernel_dmesg(station_id="{station_id}", filter_pattern="error")

Report a summary table with PASS/FAIL for each subsystem."""


@mcp.prompt()
def debug_boot_failure(station_id: str) -> str:
    """Diagnose a board that fails to boot."""
    return f"""Debug boot failure on station '{station_id}':

1. Measure PSU current/voltage: psu_measure(station_id="{station_id}")
2. Check kernel watchdog for panics: watchdog_status(station_id="{station_id}")
3. Drop and restore power: fsm_power_off(station_id="{station_id}") then fsm_energize(station_id="{station_id}")
4. Wait for serial output: board_expect(station_id="{station_id}", pattern="login:", timeout=60.0)
5. Read kernel ring buffer: kernel_dmesg(station_id="{station_id}", filter_pattern="panic|oops|error")
6. Interrogate device tree model: device_tree_read(station_id="{station_id}", path="model")

Synthesize the failure mechanism and suggest recovery actions."""


# --- CLI Entry Point ---

def main() -> None:
    """Main CLI entrypoint for pytest-mes-mcp."""
    import atexit

    structlog.configure(logger_factory=structlog.PrintLoggerFactory(file=sys.stderr))
    atexit.register(manager.disconnect_all)
    try:
        mcp.run()
    finally:
        manager.disconnect_all()


if __name__ == "__main__":
    main()
