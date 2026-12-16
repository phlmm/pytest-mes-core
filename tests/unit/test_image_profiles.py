import importlib.util
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from pydantic import SecretStr, ValidationError

from pytest_mes_core.config import (
    HostSerialConfig,
    I2cEepromConfig,
    SshTargetConfig,
    StateMachineConfig,
    StationEnvironment,
    load_toml_config,
)
from pytest_mes_core.events import PromptDetected, bus
from pytest_mes_core.state_machine import EmbeddedLinuxStateMachine, StateMachineError
from pytest_mes_core.transports.base import CommandResult
from pytest_mes_core.transports.failover import FailoverTransport
from pytest_mes_core.transports.mock import MockTransport


def _base_bom_data(with_profiles: bool = True) -> dict:
    data = {
        "station_meta": {"facility": "bench", "jig_id": "EVSE-JIG-01"},
        "ssh_targets": {
            "primary": {
                "enabled": True,
                "ip_address": "192.168.11.1",
                "user": "root",
                "identity_file": "/home/test/.ssh/id_ed25519",
            }
        },
        "state_machine": {
            "enabled": True,
            "os_user": "root",
            "os_password": "stale_password",
            "immutable_rootfs": False,
            "storage_data_encrypted": "",
        },
        "tezi_provisioning": {
            "os_ram_loader": {
                "enabled": True,
                "tezi_folder_path": "/opt/tezi/recovery",
                "payload_uri": "/opt/images/default-Tezi.tar",
            }
        },
    }
    if with_profiles:
        data["image_profiles"] = {
            "debug": {
                "payload_uri": "/opt/images/evse-image-debug-Tezi.tar",
                "immutable_rootfs": False,
                "storage_data_encrypted": "",
                "require_password": False,
            },
            "release": {
                "payload_uri": "/opt/images/evse-image-Tezi.tar",
                "immutable_rootfs": True,
                "storage_data_encrypted": "/dev/mapper/encdata",
                "require_password": True,
            },
        }
    return data


def test_hardware_config_forbids_extra_fields():
    cfg = I2cEepromConfig(bus=1, address="0x50", dut_device="/dev/evse-eeprom")
    assert cfg.dut_device == "/dev/evse-eeprom"

    with pytest.raises(ValidationError):
        I2cEepromConfig(bus=1, address="0x50", unknown_field="bad")

    with pytest.raises(ValidationError):
        SshTargetConfig(ip_address="192.168.11.1", key_filepath="/tmp/id")

    with pytest.raises(ValidationError):
        StateMachineConfig(port="/dev/ttyUSB0")

    with pytest.raises(ValidationError):
        HostSerialConfig(port="/dev/ttyUSB0", execution_lock_timeout_s=2.0)


def test_station_environment_parses_and_applies_debug_profile():
    from pytest_mes_core.plugins.core_config import apply_image_profile

    bom = StationEnvironment.model_validate(_base_bom_data())
    apply_image_profile(bom, image_mode="debug", cli_os_password="ignored", env={"MES_OS_PASSWORD": "ignored"})

    assert bom.tezi_provisioning["os_ram_loader"].payload_uri == "/opt/images/evse-image-debug-Tezi.tar"
    assert bom.state_machine.immutable_rootfs is False
    assert bom.state_machine.storage_data_encrypted is None
    assert bom.state_machine.get_os_password() is None
    assert bom.ssh_targets["primary"].identity_file == "/home/test/.ssh/id_ed25519"


def test_apply_release_profile_resolves_password_without_touching_ssh():
    from pytest_mes_core.plugins.core_config import apply_image_profile

    bom_cli = StationEnvironment.model_validate(_base_bom_data())
    apply_image_profile(bom_cli, image_mode="release", cli_os_password="cli-secret", env={"MES_OS_PASSWORD": "env-secret"})

    assert bom_cli.tezi_provisioning["os_ram_loader"].payload_uri == "/opt/images/evse-image-Tezi.tar"
    assert bom_cli.state_machine.immutable_rootfs is True
    assert bom_cli.state_machine.storage_data_encrypted == "/dev/mapper/encdata"
    assert bom_cli.state_machine.get_os_password() == "cli-secret"
    assert bom_cli.ssh_targets["primary"].password is None
    assert bom_cli.ssh_targets["primary"].identity_file == "/home/test/.ssh/id_ed25519"

    bom_env = StationEnvironment.model_validate(_base_bom_data())
    apply_image_profile(bom_env, image_mode="release", cli_os_password=None, env={"MES_OS_PASSWORD": "env-secret"})
    assert bom_env.state_machine.get_os_password() == "env-secret"

    bom_nopw_data = _base_bom_data()
    bom_nopw_data["state_machine"].pop("os_password")
    bom_nopw = StationEnvironment.model_validate(bom_nopw_data)
    apply_image_profile(bom_nopw, image_mode="release", cli_os_password=None, env={})
    assert bom_nopw.state_machine.get_os_password() is None


def test_apply_image_profile_rejects_unknown_mode_when_profiles_defined():
    from pytest_mes_core.plugins.core_config import apply_image_profile

    bom = StationEnvironment.model_validate(_base_bom_data())
    with pytest.raises(ValueError, match="Unknown image_mode"):
        apply_image_profile(bom, image_mode="factory")


def test_apply_image_profile_rejects_typo_when_no_profiles_defined():
    from pytest_mes_core.plugins.core_config import apply_image_profile

    data = _base_bom_data()
    data.pop("image_profiles", None)
    bom = StationEnvironment.model_validate(data)
    apply_image_profile(bom, image_mode="release")
    with pytest.raises(ValueError, match="Unknown image_mode 'relase'"):
        apply_image_profile(bom, image_mode="relase")


def test_fsm_password_prompt_raises_without_password_and_writes_with_password():
    serial_mock = MagicMock()

    def _gen(events):
        for ev in events:
            yield ev

    cfg_nopw = StateMachineConfig(os_password=None)
    fsm_nopw = EmbeddedLinuxStateMachine(psu=None, serial=serial_mock, ssh=None, cfg=cfg_nopw)
    fsm_nopw.event_stream = MagicMock()
    fsm_nopw.event_stream.open.return_value = _gen([
        PromptDetected(elapsed_s=0.5, prompt_type="login"),
        PromptDetected(elapsed_s=1.0, prompt_type="password"),
    ])

    with pytest.raises(StateMachineError, match="RELEASE image"):
        fsm_nopw.event_wait_for_os_shell(flush=False)

    serial_mock.reset_mock()
    cfg_pw = StateMachineConfig(os_password=SecretStr("!@Root"))
    fsm_pw = EmbeddedLinuxStateMachine(psu=None, serial=serial_mock, ssh=None, cfg=cfg_pw)
    fsm_pw.event_stream = MagicMock()
    fsm_pw.event_stream.open.return_value = _gen([
        PromptDetected(elapsed_s=0.5, prompt_type="login"),
        PromptDetected(elapsed_s=1.0, prompt_type="password"),
        PromptDetected(elapsed_s=1.2, prompt_type="shell"),
    ])

    fsm_pw.event_wait_for_os_shell(flush=False)
    serial_mock.write_line.assert_any_call("!@Root", sensitive=True)


def test_fsm_verify_linux_context_propagates_state_machine_error():
    serial_mock = MagicMock()
    cfg = StateMachineConfig()
    fsm = EmbeddedLinuxStateMachine(psu=None, serial=serial_mock, ssh=None, cfg=cfg)

    def _fail_context(_fsm):
        raise StateMachineError("Image mode mismatch: expected RELEASE dm-verity rootfs")

    fsm.register_context_validator(_fail_context)
    with pytest.raises(StateMachineError, match="Image mode mismatch"):
        fsm._verify_linux_context()


def test_promote_failover_if_primary_ready():
    from pytest_mes_core.plugins.orchestrator import _promote_failover_if_primary_ready

    primary = MagicMock()
    primary.is_connected = False
    fallback = MagicMock()
    fallback.watchdog = None
    transport = FailoverTransport(primary=primary, fallback=fallback)
    transport.is_failed_over = True

    cfg = SimpleNamespace(_mes_dut_transport=transport)
    _promote_failover_if_primary_ready(cfg)
    assert transport.is_failed_over is True

    primary.is_connected = True
    _promote_failover_if_primary_ready(cfg)
    assert transport.is_failed_over is False


EVSE_PROJECT_DIR = Path(__file__).resolve().parents[2] / "projects" / "evse-board-pytest"


def _load_evse_project_modules():
    """Load evse-board-pytest manifest and conftest cleanly without polluting sys.modules."""
    if not EVSE_PROJECT_DIR.exists():
        pytest.skip("projects/evse-board-pytest not present")

    prev_manifest = sys.modules.get("manifest")
    inserted_path = False
    if str(EVSE_PROJECT_DIR) not in sys.path:
        sys.path.insert(0, str(EVSE_PROJECT_DIR))
        inserted_path = True

    manifest_spec = importlib.util.spec_from_file_location("manifest", EVSE_PROJECT_DIR / "manifest.py")
    manifest_mod = importlib.util.module_from_spec(manifest_spec)
    sys.modules["manifest"] = manifest_mod
    assert manifest_spec.loader is not None
    manifest_spec.loader.exec_module(manifest_mod)

    conftest_spec = importlib.util.spec_from_file_location(
        "evse_board_pytest_conftest_test", EVSE_PROJECT_DIR / "conftest.py"
    )
    conftest_mod = importlib.util.module_from_spec(conftest_spec)
    assert conftest_spec.loader is not None
    conftest_spec.loader.exec_module(conftest_mod)

    def _cleanup():
        listener = getattr(conftest_mod, "_evse_listener", None)
        if listener is not None:
            try:
                bus.pm.unregister(listener)
            except Exception:
                pass
        if prev_manifest is None:
            sys.modules.pop("manifest", None)
        else:
            sys.modules["manifest"] = prev_manifest
        if inserted_path and str(EVSE_PROJECT_DIR) in sys.path:
            sys.path.remove(str(EVSE_PROJECT_DIR))

    return manifest_mod, conftest_mod, _cleanup


def test_evse_station_tomls_load_and_apply_profiles():
    if not EVSE_PROJECT_DIR.exists():
        pytest.skip("projects/evse-board-pytest not present")

    from pytest_mes_core.plugins.core_config import apply_image_profile

    expected_configs = {
        "evse_station_imx8mp.toml": "verdin-imx8mp-evse",
        "evse_station_am62.toml": "verdin-am62-evse",
    }

    for filename, machine_slug in expected_configs.items():
        path = EVSE_PROJECT_DIR / filename
        assert path.exists(), f"Missing station config: {path}"

        bom_dbg = load_toml_config(path, StationEnvironment)
        assert bom_dbg.git_auth is not None
        assert bom_dbg.git_auth.get_token() is None
        apply_image_profile(bom_dbg, "debug")
        assert machine_slug in bom_dbg.tezi_provisioning["os_ram_loader"].payload_uri
        assert "evse-image-debug-Tezi.tar" in bom_dbg.tezi_provisioning["os_ram_loader"].payload_uri
        assert bom_dbg.state_machine.immutable_rootfs is False
        assert bom_dbg.state_machine.storage_data_encrypted is None
        assert bom_dbg.state_machine.get_os_password() is None
        assert bom_dbg.ssh_targets["primary"].enabled is True
        assert bom_dbg.ssh_targets["primary"].identity_file == "/home/filipm/.ssh/id_ed25519"

        bom_rel = load_toml_config(path, StationEnvironment)
        apply_image_profile(bom_rel, "release", cli_os_password="test-pw")
        assert "evse-image-Tezi.tar" in bom_rel.tezi_provisioning["os_ram_loader"].payload_uri
        assert "evse-image-debug-Tezi.tar" not in bom_rel.tezi_provisioning["os_ram_loader"].payload_uri
        assert bom_rel.state_machine.immutable_rootfs is True
        assert bom_rel.state_machine.storage_data_encrypted == "/dev/mapper/encdata"
        assert bom_rel.state_machine.get_os_password() == "test-pw"

        bom_emc = load_toml_config(path, StationEnvironment)
        apply_image_profile(bom_emc, "emc-test")
        assert machine_slug in bom_emc.tezi_provisioning["os_ram_loader"].payload_uri
        assert "evse-image-emc-test-Tezi.tar" in bom_emc.tezi_provisioning["os_ram_loader"].payload_uri
        assert bom_emc.state_machine.immutable_rootfs is False
        assert bom_emc.state_machine.storage_data_encrypted is None
        assert bom_emc.state_machine.get_os_password() is None


def test_evse_validate_os_context_release_and_debug_modes():
    _, conftest_mod, cleanup = _load_evse_project_modules()
    try:
        release_fsm = EmbeddedLinuxStateMachine(
            psu=None,
            serial=MagicMock(),
            ssh=None,
            cfg=StateMachineConfig(immutable_rootfs=True, storage_data_encrypted="/dev/mapper/encdata"),
        )
        release_transport = MockTransport({
            "swupdate -g": "/dev/mmcblk2p2",
            "evse-factory-provision.service": "active",
            "cat /proc/mounts": (
                "rootfs / rootfs rw 0 0\n"
                "/dev/dm-0 / ext4 ro,relatime 0 0\n"
                "/dev/mapper/encdata /data ext4 rw,noatime 0 0\n"
            ),
            "/etc/shadow": "$1$salt$hashedrootpw",
        })
        release_fsm.ssh = release_transport
        conftest_mod.validate_evse_os_context(release_fsm)
        assert release_fsm.context.crypto_data_mounted is True

        # RELEASE with /dev/root mount source detected via dm-verity sysfs UUID.
        release_fsm.ssh = MockTransport({
            "swupdate -g": "/dev/mmcblk2p2",
            "evse-factory-provision.service": "active",
            "cat /proc/mounts": (
                "rootfs / rootfs rw 0 0\n"
                "/dev/root / ext4 ro,relatime 0 0\n"
                "/dev/mapper/encdata /data ext4 rw,noatime 0 0\n"
            ),
            "cat /sys/block/dm-": "CRYPT-VERITY-rootfs\n",
            "/etc/shadow": "$1$salt$hashedrootpw",
        })
        conftest_mod.validate_evse_os_context(release_fsm)

        # Mismatch: DEBUG rootfs booted while RELEASE mode is selected.
        release_fsm.ssh = MockTransport({
            "swupdate -g": "/dev/mmcblk2p2",
            "evse-factory-provision.service": "active",
            "cat /proc/mounts": (
                "rootfs / rootfs rw 0 0\n"
                "/dev/mmcblk2p2 / ext4 rw,relatime 0 0\n"
                "/dev/mmcblk2p6 /data ext4 rw,noatime 0 0\n"
            ),
            "/etc/shadow": "",
        })
        with pytest.raises(StateMachineError, match="Image mode mismatch"):
            conftest_mod.validate_evse_os_context(release_fsm)

        debug_fsm = EmbeddedLinuxStateMachine(
            psu=None,
            serial=MagicMock(),
            ssh=None,
            cfg=StateMachineConfig(immutable_rootfs=False, storage_data_encrypted=None),
        )
        debug_fsm.ssh = MockTransport({
            "swupdate -g": "/dev/mmcblk2p2",
            "evse-factory-provision.service": "active",
            "cat /proc/mounts": (
                "rootfs / rootfs rw 0 0\n"
                "/dev/mmcblk2p2 / ext4 rw,relatime 0 0\n"
                "/dev/mmcblk2p6 /data ext4 rw,noatime 0 0\n"
            ),
        })
        conftest_mod.validate_evse_os_context(debug_fsm)
        assert debug_fsm.context.crypto_data_mounted is False

        # Mismatch: RELEASE dm-verity rootfs booted while DEBUG mode is selected.
        debug_fsm.ssh = release_transport
        with pytest.raises(StateMachineError, match="Image mode mismatch"):
            conftest_mod.validate_evse_os_context(debug_fsm)
    finally:
        cleanup()


def test_evse_manifest_scraper_selects_boot0_emmc_and_uplink_nics():
    manifest_mod, _, cleanup = _load_evse_project_modules()
    try:
        carrier_sn = "TORADEX-2501-0000-BADC0FFE"
        banner = (
            "========================================================================\n"
            "  evse-nvmem-tool      1.0.0\n"
            "  Git     : main @ abc1234 (clean)\n"
            "========================================================================\n"
        )
        transport = MockTransport({
            "cat /proc/device-tree/serial-number": "07123456",
            "cat /proc/device-tree/model": "EVSE Carrier Board",
            "cat /sys/devices/soc0/family": "i.MX8M",
            "awk '/^MemTotal:": "3902",
            "cat /sys/block/mmcblk0/size": "0",
            "eth0/address": CommandResult("cat /sys/class/net/eth0/address", "", "", 1, False, 0.01),
            "eth1/address": CommandResult("cat /sys/class/net/eth1/address", "", "", 1, False, 0.01),
            "evse-nvmem-tool serial get": f"{banner}{carrier_sn}\n",
            "grep MemTotal": "MemTotal:        3996552 kB",
            'device/cid"': "150100454d4d433034",
            'size"': "15269888\n",
            "uplink0/address": "00:14:2d:aa:bb:cc",
            "plc0/address": "00:14:2d:aa:bb:cd",
            "soc0/revision": "2.0",
            "soc0/soc_id": "i.MX8MP",
            "/etc/evse-rootfs-info": "EVSE_ROOT_VERSION = 1.2.3\n",
            "/appfs/etc/evse-appfs-info": "",
        })

        scraper = manifest_mod.EvseManifestScraper(transport)
        m = scraper.harvest()

        assert m.evse_carrier_serial == carrier_sn
        assert m.emmc_cid == "150100454d4d433034"
        assert m.emmc_total_mb == (15269888 * 512) // (1024 * 1024)
        assert m.mac_address_eth0 == "00:14:2D:AA:BB:CC"
        assert m.mac_address_eth1 == "00:14:2D:AA:BB:CD"
        assert m.ram_total_mb == 3996552 // 1024
        assert m.software_manifest["RootFS"]["EVSE_ROOT_VERSION"] == "1.2.3"
        assert "boot0" in " ".join(transport.command_history)

        unprov_transport = MockTransport({
            "evse-nvmem-tool serial get": f"{banner}UNPROVISIONED_15633747\n",
        })
        m2 = manifest_mod.EvseManifestScraper(unprov_transport).harvest()
        assert m2.evse_carrier_serial == "UNPROVISIONED"
    finally:
        cleanup()


def test_genealogy_enforcer_teardown_after_power_off_to_os_transition(pytester, monkeypatch):
    if not EVSE_PROJECT_DIR.exists():
        pytest.skip("projects/evse-board-pytest not present")

    src_dir = str(Path(__file__).resolve().parents[2] / "src")
    monkeypatch.setenv("PYTHONPATH", f"{src_dir}{os.pathsep}{os.environ.get('PYTHONPATH', '')}")

    toml_path = pytester.makefile(
        ".toml",
        """
[station_meta]
facility = "bench"
jig_id = "JIG-01"

[telemetry]
exporter_type = "jsonl"
log_directory = "artifacts/evse_telemetry"

[state_machine]
enabled = true

[ssh_targets.primary]
enabled = true
ip_address = "192.168.11.1"
""",
    )

    pytester.makeconftest(
        f"""
import importlib.util
import sys
from pathlib import Path
from unittest.mock import MagicMock
import pytest

from pytest_mes_core.transports.mock import MockTransport

EVSE_DIR = Path({str(EVSE_PROJECT_DIR)!r})

@pytest.fixture(scope="session")
def psu_hardware():
    return MagicMock()

@pytest.fixture(scope="session")
def ssh_client():
    t = MockTransport({{"echo MES_HEARTBEAT": "MES_HEARTBEAT"}})
    t.connect()
    return t

@pytest.fixture(scope="session")
def serial_client():
    t = MockTransport({{"echo MES_HEARTBEAT": "MES_HEARTBEAT"}})
    t.connect()
    return t

m_spec = importlib.util.spec_from_file_location("manifest", EVSE_DIR / "manifest.py")
m_mod = importlib.util.module_from_spec(m_spec)
sys.modules["manifest"] = m_mod
m_spec.loader.exec_module(m_mod)

c_spec = importlib.util.spec_from_file_location("evse_project_conftest", EVSE_DIR / "conftest.py")
c_mod = importlib.util.module_from_spec(c_spec)
c_spec.loader.exec_module(c_mod)

_evse_genealogy_enforcer = c_mod._evse_genealogy_enforcer
dut_manifest_scraper = c_mod.dut_manifest_scraper
"""
    )

    pytester.makepyfile(
        """
import pytest
from pytest_mes_core.state_machine import DutState

@pytest.mark.requires_state(DutState.POWER_OFF)
def test_boot_then_teardown(dut_state_machine):
    dut_state_machine.machine.set_state(DutState.OS_USERLAND)
"""
    )

    result = pytester.runpytest_subprocess(
        "-p",
        "mes_core",
        "--operator-id=TEST",
        f"--env-config={toml_path}",
    )
    assert result.ret == 0, result.stdout.str() + "\n" + result.stderr.str()
    result.assert_outcomes(passed=1, errors=0)


def test_evse_legacy_tezi_devserial_and_test_02_removed():
    if not EVSE_PROJECT_DIR.exists():
        pytest.skip("projects/evse-board-pytest not present")

    _, conftest_mod, cleanup = _load_evse_project_modules()
    try:
        assert (EVSE_PROJECT_DIR / "test_02_eeprom.py").exists() is False
        assert not hasattr(conftest_mod, "PENDING_UUID_FILE")

        flash_text = (EVSE_PROJECT_DIR / "test_01_flash_som.py").read_text(encoding="utf-8")
        assert "PENDING_UUID_FILE" not in flash_text
        assert "generated_devserial" not in flash_text
        assert ".write_text(generated_uuid" not in flash_text
    finally:
        cleanup()


def test_cli_accepts_custom_emc_test_image_mode_and_rejects_unknown(pytester, monkeypatch):
    src_dir = str(Path(__file__).resolve().parents[2] / "src")
    monkeypatch.setenv("PYTHONPATH", f"{src_dir}{os.pathsep}{os.environ.get('PYTHONPATH', '')}")

    toml_path = pytester.makefile(
        ".toml",
        """
[station_meta]
facility = "bench"
jig_id = "JIG-01"

[telemetry]
exporter_type = "jsonl"
log_directory = "artifacts/evse_telemetry"

[state_machine]
enabled = true

[tezi_provisioning.os_ram_loader]
enabled = true
tezi_folder_path = "/opt/tezi/recovery"
payload_uri = "/opt/images/default-Tezi.tar"

[image_profiles.emc-test]
payload_uri = "/opt/images/evse-image-emc-test-Tezi.tar"
immutable_rootfs = false
storage_data_encrypted = ""
require_password = false
""",
    )

    pytester.makepyfile(
        """
def test_emc_profile_applied(mes_env):
    assert mes_env.tezi_provisioning["os_ram_loader"].payload_uri == "/opt/images/evse-image-emc-test-Tezi.tar"
    assert mes_env.state_machine.immutable_rootfs is False
    assert mes_env.state_machine.storage_data_encrypted is None
    assert mes_env.state_machine.get_os_password() is None
"""
    )

    ok_res = pytester.runpytest_subprocess(
        "-p",
        "no:mes_core",
        "-p",
        "pytest_mes_core.plugin",
        "--operator-id=OP-EMC",
        "--image-mode=emc-test",
        "--mock-hardware",
        f"--env-config={toml_path}",
    )
    assert ok_res.ret == 0, ok_res.stdout.str() + "\n" + ok_res.stderr.str()
    ok_res.assert_outcomes(passed=1)

    bad_res = pytester.runpytest_subprocess(
        "-p",
        "no:mes_core",
        "-p",
        "pytest_mes_core.plugin",
        "--operator-id=OP-EMC",
        "--image-mode=nonexistent",
        "--mock-hardware",
        f"--env-config={toml_path}",
    )
    assert bad_res.ret == 2
    combined = bad_res.stdout.str() + "\n" + bad_res.stderr.str()
    assert "[CONFIG FATAL]" in combined
