import importlib.util
import sys
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from pytest_mes_core.config import I2cEepromConfig
from pytest_mes_core.transports.base import CommandResult

EVSE_PROJECT_DIR = Path(__file__).resolve().parents[2] / "projects" / "evse-board-pytest"
# The project's conftest registers host_hardware; these tests import its modules without it.
pytestmark = pytest.mark.filterwarnings("ignore:Unknown pytest.mark.host_hardware")


def _load_test_08():
    if not EVSE_PROJECT_DIR.exists():
        pytest.skip("projects/evse-board-pytest not present")
    prev_manifest = sys.modules.get("manifest")
    m_spec = importlib.util.spec_from_file_location("manifest", EVSE_PROJECT_DIR / "manifest.py")
    m_mod = importlib.util.module_from_spec(m_spec)
    assert m_spec.loader is not None
    sys.modules["manifest"] = m_mod
    try:
        m_spec.loader.exec_module(m_mod)
        spec = importlib.util.spec_from_file_location("evse_test_08_cal", EVSE_PROJECT_DIR / "test_08_calibration.py")
        mod = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(mod)
        return mod
    finally:
        if prev_manifest is None:
            sys.modules.pop("manifest", None)
        else:
            sys.modules["manifest"] = prev_manifest


def _valid_cal_dict(**overrides) -> dict:
    base = {
        "CP_ZerroU": 1.614,
        "CP_MultiplierU": 9.262,
        "EVCT_Uref": 2.497,
        "EVCT_Rb": 10.6,
        "EVCT1_Ra": 2007.0,
        "EVCT1_Rm": 119.5,
        "EVCT1_Ku": 16.09,
        "EVCT2_Ra": 2004.0,
        "EVCT2_Rm": 119.6,
        "EVCT2_Ku": 16.17,
        "HVMEAS_KUhv": 8.094,
        "HVMEAS_KUr": 5946.0,
        "HVMEAS_Vos": -1.9,
    }
    base.update(overrides)
    return base


def test_calibration_schema_enforces_daemon_invariants():
    mod = _load_test_08()
    valid = mod.CalibrationSchema(**_valid_cal_dict())
    assert valid.HVMEAS_Vos == -1.9

    bad_cases = [
        {"CP_ZerroU": 0.0},
        {"CP_ZerroU": -1.0},
        {"CP_MultiplierU": 0.0},
        {"HVMEAS_KUhv": 0.0},
        {"HVMEAS_KUr": -2.0},
        {"EVCT_Uref": 0.0},
        {"EVCT_Rb": 0.0},
        {"CP_ZerroU": "nan"},
        {"HVMEAS_Vos": "inf"},
    ]
    for override in bad_cases:
        with pytest.raises(ValidationError):
            mod.CalibrationSchema(**_valid_cal_dict(**override))


def test_find_calibration_file_anchored_and_zero_padded(tmp_path):
    mod = _load_test_08()
    rel_dir = tmp_path / "DCCC" / "R1.1"
    rel_dir.mkdir(parents=True)

    (rel_dir / "SN_006_CalibrationValues.txt").write_text(
        "# This is for S/N - 006\n# This is for S/N - 006\n[CalibrationValues]\nCP_ZerroU = 1.607\n",
        encoding="utf-8",
    )
    (rel_dir / "SN_0060_CalibrationValues.txt").write_text(
        "# This is for S/N - 0060\n[CalibrationValues]\nCP_ZerroU = 1.620\n",
        encoding="utf-8",
    )
    (rel_dir / "SN_007_CalibrationValues.txt").write_text(
        "# This is for S/N - 007\n[CalibrationValues]\nCP_ZerroU = 1.614\n",
        encoding="utf-8",
    )

    path_006, content_006 = mod.find_calibration_file_in_dir(str(tmp_path), "006")
    assert Path(path_006).name == "SN_006_CalibrationValues.txt"
    assert "1.607" in content_006

    path_7, content_7 = mod.find_calibration_file_in_dir(str(tmp_path), "7")
    assert Path(path_7).name == "SN_007_CalibrationValues.txt"
    assert "1.614" in content_7


def test_parse_nvmem_cal_dump():
    mod = _load_test_08()
    banner = (
        "========================================================================\n"
        "  evse-nvmem-tool      1.0.0\n"
        "========================================================================\n"
        "Serial : TORADEX-2501-0000-BADC0DE00001\n"
        "Slot   : 0\n"
        "Calibrations:\n"
        "  CP_ZerroU       (ID  1): 1.614000\n"
        "  CP_MultiplierU  (ID  2): 9.262000\n"
        "  EVCT_Uref       (ID  3): 2.497000\n"
        "  EVCT_Rb         (ID  4): 10.600000\n"
        "  EVCT1_Ku        (ID  5): 16.090000\n"
        "  EVCT1_Ra        (ID  6): 2007.000000\n"
        "  EVCT1_Rm        (ID  7): 119.500000\n"
        "  EVCT2_Ku        (ID  8): 16.170000\n"
        "  EVCT2_Ra        (ID  9): 2004.000000\n"
        "  EVCT2_Rm        (ID 10): 119.600000\n"
        "  HVMEAS_KUhv     (ID 11): 8.094000\n"
        "  HVMEAS_KUr      (ID 12): 5946.000000\n"
        "  HVMEAS_Vos      (ID 13): -1.900000\n"
    )
    parsed = mod.parse_nvmem_cal_dump(banner)
    assert len(parsed) == 13
    assert parsed["CP_ZerroU"] == pytest.approx(1.614)
    assert parsed["HVMEAS_Vos"] == pytest.approx(-1.9)


def _make_cal_txt() -> str:
    return "\n".join(
        [
            "# This is for S/N - 007",
            "[CalibrationValues]",
            "CP_ZerroU = 1.614",
            "CP_MultiplierU = 9.262",
            "EVCT_Uref = 2.497",
            "EVCT_Rb = 10.6",
            "EVCT1_Ku = 16.09",
            "EVCT1_Ra = 2007",
            "EVCT1_Rm = 119.5",
            "EVCT2_Ku = 16.17",
            "EVCT2_Ra = 2004",
            "EVCT2_Rm = 119.6",
            "HVMEAS_KUhv = 8.094",
            "HVMEAS_KUr = 5946",
            "HVMEAS_Vos = -1.9 # Unit: Millivolts (mV)",
            "",
        ]
    )


def _make_fake_cal_transport(
    mod,
    initial_serial: str = "TORADEX-2501-0000-BADC0DE00001",
    mismatch_dump: bool = False,
    raw_eeprom_hex: str = "ff" * 256,
    active_units: tuple[str, ...] = (),
    serial_get_ok: bool = True,
):
    class _FakeCalTransport:
        def __init__(self) -> None:
            self.nvmem_serial = initial_serial
            self.mismatch_dump = mismatch_dump
            self.raw_eeprom_hex = raw_eeprom_hex
            self.active_units = set(active_units)
            self.command_history: list[str] = []
            self.hex_buffers: dict[str, str] = {}
            self.files: dict[str, str] = {
                "/data/var/SECC_DC_Server/SECC_DC_Server.ini": (
                    "[STATION]\n"
                    "NvmemPath = /dev/evse-eeprom\n"
                    "[CalibrationValues]\n"
                    "CP_ZerroU = 1.607\n"
                    "HVMEAS_Vos = 1.9 # Unit: Millivolts (mV) - Can be negative\n"
                ),
                "/usr/share/SECC_PCB_Test/SECC_PCB_Test.ini": (
                    "[STATION]\n"
                    "NvmemPath = /dev/evse-eeprom\n"
                    "[CalibrationValues]\n"
                    "CP_ZerroU = 1.607\n"
                ),
                "/data/var/EVSE_Service/EVSE_Service.ini": "[General]\nHW_SN_CARRIER = 000\n",
            }
            self.nvmem_cals: dict[str, float] = {}

        def safe_run(self, cmd: str, timeout_s: float = 30.0, check_exit_code: bool = False, **kwargs):
            self.command_history.append(cmd)
            if cmd.startswith("cat "):
                path = cmd.split()[1]
                if path in self.files:
                    return CommandResult(cmd, self.files[path], "", 0, True, 0.01)
                return CommandResult(cmd, "", "No such file", 1, False, 0.01)
            if cmd.startswith("mkdir -p "):
                return CommandResult(cmd, "", "", 0, True, 0.01)
            if cmd.startswith("rm -f "):
                for token in cmd.split()[2:]:
                    self.hex_buffers.pop(token, None)
                return CommandResult(cmd, "", "", 0, True, 0.01)
            if cmd.startswith("printf '%s' '"):
                chunk = cmd.split("printf '%s' '", 1)[1].split("' >> ", 1)[0]
                hex_path = cmd.rsplit(" >> ", 1)[1].strip()
                self.hex_buffers[hex_path] = self.hex_buffers.get(hex_path, "") + chunk
                return CommandResult(cmd, "", "", 0, True, 0.01)
            if cmd.startswith("xxd -r -p "):
                hex_path = cmd.split()[3]
                mv_part = cmd.split("mv ", 1)[1].split(" && ", 1)[0]
                _, target_path = mv_part.split()
                self.files[target_path] = bytes.fromhex(self.hex_buffers[hex_path]).decode("utf-8")
                return CommandResult(cmd, "", "", 0, True, 0.01)
            if cmd.startswith("xxd -p "):
                return CommandResult(cmd, self.raw_eeprom_hex, "", 0, True, 0.01)
            if cmd.startswith("systemctl is-active "):
                unit = cmd.split()[2]
                return CommandResult(cmd, "active\n" if unit in self.active_units else "inactive\n", "", 0, True, 0.01)
            if " serial get" in cmd:
                if not serial_get_ok:
                    return CommandResult(cmd, "", "", 1, False, 0.01)
                return CommandResult(cmd, f"====\n{self.nvmem_serial}\n", "", 0, True, 0.01)
            if " serial set " in cmd:
                new_serial = cmd.split(" serial set ", 1)[1].split("'", 2)[1]
                self.nvmem_serial = new_serial
                return CommandResult(cmd, f"====\nSerial set to: {self.nvmem_serial}\n", "", 0, True, 0.01)
            if " cal load " in cmd:
                ini_path = cmd.split(" cal load ", 1)[1].split()[0]
                parser = mod._new_ini_parser()
                parser.read_string(self.files[ini_path])
                for k, v in parser["CalibrationValues"].items():
                    if k != "HW_SN":
                        self.nvmem_cals[k] = float(v)
                return CommandResult(
                    cmd,
                    "========================================================================\n"
                    f"Successfully loaded {len(self.nvmem_cals)} calibrations from {ini_path}\n",
                    "",
                    0,
                    True,
                    0.01,
                )
            if " validate" in cmd:
                valid = not self.nvmem_serial.startswith("UNPROVISIONED") or bool(self.nvmem_cals)
                out = f"Valid      : {'yes' if valid else 'no'}\nActive slot: {0 if valid else -1}\n"
                res = CommandResult(cmd, out, "", 0 if valid else 2, valid, 0.01)
                if check_exit_code and not res.ok:
                    raise RuntimeError(f"validate failed: {out}")
                return res
            if " cal dump" in cmd:
                lines = [
                    "========================================================================",
                    "  evse-nvmem-tool 1.0.0",
                    "========================================================================",
                    f"Serial : {self.nvmem_serial}",
                    "Calibrations:",
                ]
                for idx, (k, v) in enumerate(self.nvmem_cals.items(), start=1):
                    out_v = 9.999 if (self.mismatch_dump and k == "CP_ZerroU") else v
                    lines.append(f"  {k:<15} (ID {idx:2d}): {out_v:.6f}")
                return CommandResult(cmd, "\n".join(lines) + "\n", "", 0, True, 0.01)
            if cmd.startswith("systemctl try-restart "):
                return CommandResult(cmd, "", "", 0, True, 0.01)
            return CommandResult(cmd, "", "unexpected", 1, False, 0.01)

    return _FakeCalTransport()


def _make_cal_ctx(board_serial: str = "UNKNOWN", force_overwrite: bool = False):
    mes_env = SimpleNamespace(
        i2c_eeprom={
            "carrier": I2cEepromConfig(
                enabled=True,
                bus=1,
                address="0x50",
                dut_device="/sys/bus/i2c/devices/1-0050/eeprom",
            )
        }
    )
    options = {
        "--hw-sn": "7",
        "--board-serial": board_serial,
        "--force-eeprom-overwrite": force_overwrite,
        "--calibration-git-user": None,
        "--calibration-git-ignore-ssl": False,
        "--calibration-git-token": None,
        "--calibration-client-cert": None,
        "--calibration-client-key": None,
        "verbose": 0,
    }
    sink = SimpleNamespace(context=SimpleNamespace(dut_manifest={}))
    request = SimpleNamespace(
        config=SimpleNamespace(
            getoption=lambda name, default=None: options.get(name, default),
            _mes_bom=SimpleNamespace(git_auth=None),
            _metadata={},
            _mes_telemetry_sink=sink,
        )
    )
    mes_record = SimpleNamespace(metrics={}, context={})
    fsm = SimpleNamespace(
        context=SimpleNamespace(manifest=SimpleNamespace(evse_carrier_serial="UNKNOWN"), custom_data={})
    )
    capfd = SimpleNamespace(disabled=nullcontext)
    return mes_env, request, mes_record, fsm, sink, capfd


def test_apply_calibration_values_updates_inis_and_nvmem_and_restarts_services(monkeypatch):
    mod = _load_test_08()
    cal_txt = _make_cal_txt()
    git_invocations = []

    def _fake_git_run(cmd, check=False, env=None, capture_output=True, text=True):
        git_invocations.append((cmd, env))
        target_dir = Path(cmd[-1])
        cal_dir = target_dir / "DCCC" / "R1.1"
        cal_dir.mkdir(parents=True, exist_ok=True)
        (cal_dir / "SN_007_CalibrationValues.txt").write_text(cal_txt, encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(mod.subprocess, "run", _fake_git_run)

    mes_env, request, mes_record, fsm, sink, capfd = _make_cal_ctx(board_serial="UNKNOWN", force_overwrite=False)
    transport = _make_fake_cal_transport(mod, initial_serial="TORADEX-2501-0000-BADC0DE00001")
    mod.test_apply_calibration_values(
        mes_env=mes_env,
        dut_transport=transport,
        mes_record=mes_record,
        request=request,
        capfd=capfd,
        dut_state_machine=fsm,
        telemetry_sink=sink,
    )

    assert git_invocations
    clone_cmd, clone_env = git_invocations[0]
    assert clone_cmd[-2] == "git@jirasrv.int.daisytechbg.com:stations/dc/calibrationvalues.git"
    assert clone_env["GIT_TERMINAL_PROMPT"] == "0"
    assert not any(" serial set " in c for c in transport.command_history)

    pcb_ini = transport.files["/data/var/SECC_PCB_Test/SECC_PCB_Test.ini"]
    assert "[STATION]" in pcb_ini
    assert "NvmemPath = /dev/evse-eeprom" in pcb_ini
    assert "CP_ZerroU= 1.614" in pcb_ini

    secc_ini = transport.files["/data/var/SECC_DC_Server/SECC_DC_Server.ini"]
    assert "HVMEAS_Vos= -1.9" in secc_ini

    evse_ini = transport.files["/data/var/EVSE_Service/EVSE_Service.ini"]
    assert "DevSerial = TORADEX-2501-0000-BADC0DE00001" in evse_ini
    assert "HW_SN_CARRIER= 7" in evse_ini
    assert sink.context.dut_manifest["evse_carrier_serial"] == "TORADEX-2501-0000-BADC0DE00001"

    assert any(
        "evse-nvmem-tool --path /sys/bus/i2c/devices/1-0050/eeprom cal load /data/var/SECC_DC_Server/SECC_DC_Server.ini"
        in c
        for c in transport.command_history
    )
    dump_idx = next(i for i, c in enumerate(transport.command_history) if " cal dump" in c)
    restart_idx = next(
        i for i, c in enumerate(transport.command_history) if "systemctl try-restart secc-dc-server.service" in c
    )
    assert restart_idx > dump_idx
    assert mes_record.metrics["calib_HVMEAS_Vos"] == pytest.approx(-1.9)

    bad_transport = _make_fake_cal_transport(mod, mismatch_dump=True)
    with pytest.raises(AssertionError, match="NVMEM mismatch"):
        mod.test_apply_calibration_values(
            mes_env=mes_env,
            dut_transport=bad_transport,
            mes_record=SimpleNamespace(metrics={}, context={}),
            request=request,
            capfd=capfd,
            dut_state_machine=fsm,
            telemetry_sink=sink,
        )


def test_apply_calibration_values_provisions_dut_serial_and_handles_overwrite_and_tty(monkeypatch):
    mod = _load_test_08()
    cal_txt = _make_cal_txt()
    git_invocations = []

    def _fake_git_run(cmd, check=False, env=None, capture_output=True, text=True):
        git_invocations.append((cmd, env))
        target_dir = Path(cmd[-1])
        cal_dir = target_dir / "DCCC" / "R1.1"
        cal_dir.mkdir(parents=True, exist_ok=True)
        (cal_dir / "SN_007_CalibrationValues.txt").write_text(cal_txt, encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(mod.subprocess, "run", _fake_git_run)

    # 1. Unprovisioned EEPROM + --board-serial: write serial + 13 calibrations + update INI & genealogy.
    target_sn = "TORADEX-0CCF-4CC1-97D5-AE03C0DCEA05"
    mes_env1, req1, rec1, fsm1, sink1, capfd1 = _make_cal_ctx(board_serial=target_sn, force_overwrite=False)
    t1 = _make_fake_cal_transport(mod, initial_serial="UNPROVISIONED_15633747")
    mod.test_apply_calibration_values(
        mes_env=mes_env1,
        dut_transport=t1,
        mes_record=rec1,
        request=req1,
        capfd=capfd1,
        dut_state_machine=fsm1,
        telemetry_sink=sink1,
    )
    expected_set = f"evse-nvmem-tool --path /sys/bus/i2c/devices/1-0050/eeprom serial set '{target_sn}'"
    assert any(expected_set in c for c in t1.command_history)
    assert len(t1.nvmem_cals) == 13
    assert t1.nvmem_serial == target_sn
    assert any(" validate" in c for c in t1.command_history)
    assert any(" cal dump" in c for c in t1.command_history)
    assert "DevSerial = TORADEX-0CCF-4CC1-97D5-AE03C0DCEA05" in t1.files["/data/var/EVSE_Service/EVSE_Service.ini"]
    assert rec1.context["board_serial"] == target_sn
    assert fsm1.context.manifest.evse_carrier_serial == target_sn
    assert sink1.context.dut_manifest["evse_carrier_serial"] == target_sn

    # 2. Provisioned EEPROM + --board-serial + --force-eeprom-overwrite=False: preserve existing serial.
    existing_sn = "TORADEX-2501-0000-BADC0DE00001"
    mes_env2, req2, rec2, fsm2, sink2, capfd2 = _make_cal_ctx(board_serial="TORADEX-NEW-0001", force_overwrite=False)
    t2 = _make_fake_cal_transport(mod, initial_serial=existing_sn)
    mod.test_apply_calibration_values(
        mes_env=mes_env2,
        dut_transport=t2,
        mes_record=rec2,
        request=req2,
        capfd=capfd2,
        dut_state_machine=fsm2,
        telemetry_sink=sink2,
    )
    assert not any(" serial set " in c for c in t2.command_history)
    assert t2.nvmem_serial == existing_sn
    assert rec2.context["board_serial"] == existing_sn
    assert sink2.context.dut_manifest["evse_carrier_serial"] == existing_sn

    # 3. Provisioned EEPROM + --board-serial + --force-eeprom-overwrite=True: overwrite serial.
    mes_env3, req3, rec3, fsm3, sink3, capfd3 = _make_cal_ctx(board_serial="TORADEX-NEW-0001", force_overwrite=True)
    t3 = _make_fake_cal_transport(mod, initial_serial=existing_sn)
    mod.test_apply_calibration_values(
        mes_env=mes_env3,
        dut_transport=t3,
        mes_record=rec3,
        request=req3,
        capfd=capfd3,
        dut_state_machine=fsm3,
        telemetry_sink=sink3,
    )
    assert any(
        "evse-nvmem-tool --path /sys/bus/i2c/devices/1-0050/eeprom serial set 'TORADEX-NEW-0001'" in c
        for c in t3.command_history
    )
    assert t3.nvmem_serial == "TORADEX-NEW-0001"
    assert rec3.context["board_serial"] == "TORADEX-NEW-0001"
    assert sink3.context.dut_manifest["evse_carrier_serial"] == "TORADEX-NEW-0001"

    # 4. Unprovisioned EEPROM + --board-serial="UNKNOWN" + no TTY: fail fast before git clone.
    git_invocations.clear()
    monkeypatch.delenv("EVSE_BOARD_SERIAL", raising=False)
    real_open = open

    def _no_tty_open(file, *args, **kwargs):
        if str(file) == "/dev/tty":
            raise OSError("No such device or address")
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr("builtins.open", _no_tty_open)
    mes_env4, req4, rec4, fsm4, sink4, capfd4 = _make_cal_ctx(board_serial="UNKNOWN", force_overwrite=False)
    t4 = _make_fake_cal_transport(mod, initial_serial="UNPROVISIONED_15633747")
    with pytest.raises(pytest.fail.Exception):
        mod.test_apply_calibration_values(
            mes_env=mes_env4,
            dut_transport=t4,
            mes_record=rec4,
            request=req4,
            capfd=capfd4,
            dut_state_machine=fsm4,
            telemetry_sink=sink4,
        )
    assert git_invocations == []


def _run_cal(mod, monkeypatch, transport, board_serial="TORADEX-NEW-0001", force=False, git_auth=None):
    cal_txt = _make_cal_txt()
    git_invocations = []

    def _fake_git_run(cmd, check=False, env=None, capture_output=True, text=True):
        git_invocations.append((cmd, env))
        cal_dir = Path(cmd[-1]) / "DCCC" / "R1.1"
        cal_dir.mkdir(parents=True, exist_ok=True)
        (cal_dir / "SN_007_CalibrationValues.txt").write_text(cal_txt, encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(mod.subprocess, "run", _fake_git_run)
    mes_env, request, mes_record, fsm, sink, capfd = _make_cal_ctx(board_serial=board_serial, force_overwrite=force)
    if git_auth is not None:
        request.config._mes_bom = SimpleNamespace(git_auth=git_auth)
    mod.test_apply_calibration_values(
        mes_env=mes_env, dut_transport=transport, mes_record=mes_record, request=request,
        capfd=capfd, dut_state_machine=fsm, telemetry_sink=sink,
    )
    return git_invocations


@pytest.mark.parametrize("raw_hex", ["00" * 256, "ff" * 256], ids=["zeros", "ones"])
def test_unprovisioned_blank_eeprom_gets_serial(monkeypatch, raw_hex):
    mod = _load_test_08()
    t = _make_fake_cal_transport(mod, initial_serial="UNPROVISIONED_08622246", raw_eeprom_hex=raw_hex)
    _run_cal(mod, monkeypatch, t)
    assert t.nvmem_serial == "TORADEX-NEW-0001"


def test_unprovisioned_text_on_corrupt_eeprom_never_overwrites(monkeypatch):
    """evse-nvmem-tool prints UNPROVISIONED_ for a CRC/I2C failure too: data present means refuse."""
    mod = _load_test_08()
    t = _make_fake_cal_transport(mod, initial_serial="UNPROVISIONED_08622246", raw_eeprom_hex="a5" * 128 + "ff" * 128)
    with pytest.raises(pytest.fail.Exception, match="holds data but no valid NVMEM slot"):
        _run_cal(mod, monkeypatch, t)
    assert not any(" serial set " in c or " cal load " in c for c in t.command_history)


def test_failed_serial_read_never_overwrites(monkeypatch):
    mod = _load_test_08()
    t = _make_fake_cal_transport(mod, initial_serial="UNPROVISIONED_08622246", serial_get_ok=False)
    with pytest.raises(pytest.fail.Exception, match="serial get failed"):
        _run_cal(mod, monkeypatch, t)
    assert not any(" serial set " in c for c in t.command_history)


def test_calibration_token_and_ca_go_through_env_not_argv(monkeypatch, tmp_path):
    mod = _load_test_08()
    ca = tmp_path / "server.pem"
    ca.write_text("-----BEGIN CERTIFICATE-----\n", encoding="utf-8")
    auth = SimpleNamespace(user="op", ca_cert=str(ca), ignore_ssl=False, get_token=lambda: "s3cr3t-token",
                           client_cert=None, client_key=None)
    t = _make_fake_cal_transport(mod)
    invocations = _run_cal(mod, monkeypatch, t, git_auth=auth)
    cmd, env = invocations[0]
    assert all("s3cr3t" not in arg and "Authorization" not in arg for arg in cmd)
    cfg = {env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"] for i in range(int(env["GIT_CONFIG_COUNT"]))}
    assert cfg["http.sslCAInfo"] == str(ca)
    assert cfg["http.extraHeader"].startswith("Authorization: Basic ")
    assert "GIT_SSL_NO_VERIFY" not in env


def test_calibration_values_outside_fleet_range_are_rejected():
    mod = _load_test_08()
    mod.CalibrationSchema(**_valid_cal_dict())
    with pytest.raises(ValidationError):
        mod.CalibrationSchema(**_valid_cal_dict(EVCT_Uref=25.0))  # decimal-point typo


def test_running_daemon_must_come_back_after_calibration_restart(monkeypatch):
    mod = _load_test_08()
    monkeypatch.setattr(mod, "DAEMON_RESTART_TIMEOUT_S", 0.0)
    t = _make_fake_cal_transport(mod, active_units=("secc-dc-server.service",))
    real_run = t.safe_run

    def crash_after_restart(cmd, *a, **kw):
        if cmd.startswith("systemctl try-restart "):
            t.active_units.clear()
        return real_run(cmd, *a, **kw)

    t.safe_run = crash_after_restart
    with pytest.raises(AssertionError, match="secc-dc-server.service did not come back"):
        _run_cal(mod, monkeypatch, t)
