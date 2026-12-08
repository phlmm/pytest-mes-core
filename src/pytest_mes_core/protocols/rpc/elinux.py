import time
from typing import Callable, Optional, Type, TypeVar

import structlog
from pydantic import BaseModel

from .base import RpcClientBase

logger = structlog.get_logger('mes_core.protocols.rpc.elinux')

TMessage = TypeVar('TMessage', bound=BaseModel)

class ELinuxJsonRpcClient(RpcClientBase[BaseModel]):
    """
    RPC Client for Embedded Linux targets.
    Communicates via newline-delimited JSON payloads over TCP/Unix sockets.
    """
    def __init__(self, tx_func: Callable[[bytes], None], rx_func: Callable[[int], bytes], timeout_s: float = 5.0):
        self.tx_func = tx_func
        self.rx_func = rx_func
        self.timeout_s = timeout_s

    def invoke(self, request: BaseModel, response_type: Type[TMessage]) -> Optional[TMessage]:
        payload_str = request.model_dump_json() + "\n"
        self.tx_func(payload_str.encode('utf-8'))

        response_buffer = bytearray()
        got_newline = False
        t0 = time.perf_counter()
        while time.perf_counter() - t0 < self.timeout_s:
            chunk = self.rx_func(1)
            if not chunk:
                time.sleep(0.01)
                continue
            newline_idx = chunk.find(b'\n')
            if newline_idx != -1:
                response_buffer.extend(chunk[:newline_idx + 1])
                got_newline = True
                break
            response_buffer.extend(chunk)

        if not got_newline:
            logger.error("elinux_json_rpc_timed_out")
            return None

        try:
            response_str = response_buffer.decode('utf-8').strip()
            if not response_str:
                return None
            return response_type.model_validate_json(response_str)
        except Exception as e:
            logger.error("elinux_json_rpc_decode_failed", error=str(e))
            return None
