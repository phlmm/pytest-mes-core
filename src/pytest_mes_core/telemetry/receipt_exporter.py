import time
from datetime import datetime
from pathlib import Path
from typing import Dict, Optional, Tuple, Union

import structlog

from pytest_mes_core.telemetry.base import StationContext, TestRecord, sanitize_filename_component

logger = structlog.get_logger('mes_core.telemetry.receipt')

class OperatorReceiptExporter:
    """
    Human-Readable Data Sink.
    Generates a simple .txt summary with a highly visible filename (PASS_14-30_SN-123.txt).
    """

    def __init__(self, base_log_dir: Path):
        self.base_log_dir = base_log_dir
        self.total_tests = 0
        self.failed_tests = 0
        self.skipped_tests = 0
        self._outcomes: Dict[Tuple[str, int], str] = {}
        self.start_time: Optional[float] = None
        self._context: Optional[StationContext] = None

    @property
    def context(self) -> Optional[StationContext]:
        return self._context

    def start_session(self, context: StationContext) -> None:
        """Initializes the session.

        Args:
            context: The station metadata context for this session.
        """
        self._context = context
        self.total_tests = 0
        self.failed_tests = 0
        self.skipped_tests = 0
        self._outcomes.clear()
        self.start_time = time.perf_counter()


    def emit_record(self, record: TestRecord) -> None:
        """Updates internal statistics based on the emitted test record.

        Deduplicates retried test attempts by overwriting the latest outcome for
        each (test_name, stress_loop_iteration) pair.
        """
        loop_iter = int(record.context.get("stress_loop_iteration", 1))
        key = (record.test_name, loop_iter)
        if record.outcome == "skipped":
            outcome = "skipped"
        elif record.outcome == "failed" or (record.outcome == "unknown" and not record.passed):
            outcome = "failed"
        else:
            outcome = "passed"
        self._outcomes[key] = outcome
        self.total_tests = len(self._outcomes)
        self.skipped_tests = sum(1 for v in self._outcomes.values() if v == "skipped")
        self.failed_tests = sum(1 for v in self._outcomes.values() if v == "failed")


    def end_session(self, session_passed: Union[bool, StationContext] = True) -> None:
        """Finalizes the run and writes the receipt file.

        Args:
            session_passed: True if all tests passed, False otherwise.
        """
        if not self._context:
            return
        passed_flag = (self.failed_tests == 0) if isinstance(session_passed, StationContext) else bool(session_passed)
        date_str = datetime.now().strftime('%Y-%m-%d')
        receipt_dir = self.base_log_dir / 'operator_receipts' / date_str
        receipt_dir.mkdir(parents=True, exist_ok=True)
        status = 'PASS' if passed_flag else 'FAIL'
        time_str = datetime.now().strftime('%H-%M-%S')
        run_id = self._context.run_id
        safe_run_id = sanitize_filename_component(run_id)
        safe_operator = sanitize_filename_component(self._context.operator_id)
        serial = self._context.dut_serial
        safe_serial = sanitize_filename_component(serial)
        hw_sn = self._context.dut_manifest.get('HW_SN_CARRIER', '') if self._context.dut_manifest else ''
        safe_hw_sn = sanitize_filename_component(hw_sn) if hw_sn else ''
        hw_sn_part = f'_HW-{safe_hw_sn}' if safe_hw_sn else ''
        filename = f'{status}_{time_str}_{safe_operator}_SN-{safe_serial}{hw_sn_part}_{safe_run_id}.txt'
        filepath = receipt_dir / filename
        duration = round(time.perf_counter() - self.start_time, 2) if self.start_time else 0.0
        hw_sn_line = f'PCB HW SN    : {hw_sn}\n' if hw_sn else ''
        receipt_body = f'=== EOL TEST RECEIPT ===\nRun ID       : {run_id}\nStatus       : {status}\nJig ID       : {self._context.jig_id}\nOperator     : {self._context.operator_id}\nDUT Serial   : {serial}\n{hw_sn_line}Duration     : {duration} seconds\n------------------------\nTotal Tests  : {self.total_tests}\nSkipped Tests : {self.skipped_tests}\nFailed Tests : {self.failed_tests}\n========================\n'
        with open(filepath, 'w', encoding='utf-8') as f:
            f.write(receipt_body)
        logger.info('generated_operator_receipt_name', name=filepath.name)
