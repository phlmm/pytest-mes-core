import base64
import hashlib
import shlex
import time
from pathlib import Path

import structlog

from pytest_mes_core.protocols.base import ValidatorResult
from pytest_mes_core.provisioning.base import ProvisioningError
from pytest_mes_core.transports.base import DutTransport

logger = structlog.get_logger('mes_core.provisioning.pki')

class PkiProvisioner:
    """
    Cryptographically secure injector for End-Of-Line Certificate Provisioning.
    Defeats missing SFTP servers on raw embedded targets by using POSIX heredocs.
    """

    @staticmethod
    def provision_credential(transport: DutTransport, local_filepath: Path, remote_dest: str, permissions: str='400') -> None:
        """Pushes a local certificate/key to the DUT over ANY transport (SSH or Serial).

        Enforces strict chmod permissions and cryptographically verifies the transit.
        """
        if not local_filepath.exists():
            err_msg = f'Local credential file not found at {local_filepath}'
            logger.critical('fatal_err_msg', err_msg=err_msg)
            raise ProvisioningError(err_msg)
        hasher = hashlib.sha256()
        with open(local_filepath, 'rb') as f:
            raw_data = f.read()
            hasher.update(raw_data)
        local_hash = hasher.hexdigest()
        q_dest = shlex.quote(remote_dest)
        q_perm = shlex.quote(str(permissions))
        logger.info('injecting_name_to_remote_dest_sha256_val', name=local_filepath.name, remote_dest=remote_dest, val=local_hash[:8])
        check_cmd = f"sha256sum {q_dest} 2>/dev/null | awk '{{print $1}}'"
        logger.debug('executing_idempotency_check_check_cmd', check_cmd=check_cmd)
        res_check = transport.safe_run(check_cmd)
        if res_check.exited == 0 and res_check.stdout.strip() == local_hash:
            logger.info('[PKI] Credential already exists on target with correct hash. Skipping transit.')
            logger.debug('enforcing_strict_permissions_chmod_permissions_remote_dest', permissions=permissions, remote_dest=remote_dest)
            res_chmod = transport.safe_run(f'chmod {q_perm} {q_dest}')
            if res_chmod.exited != 0:
                raise ProvisioningError(f'Failed to enforce permissions on {remote_dest}: {res_chmod.stderr.strip()}')
            return
        b64_string = base64.b64encode(raw_data).decode('utf-8')
        b64_chunks = [b64_string[i:i + 64] for i in range(0, len(b64_string), 64)]
        logger.debug('base64_payload_formatted_val_lines_val_1_bytes', val=len(b64_chunks), val_1=len(b64_string))
        remote_dir = '/'.join(remote_dest.split('/')[:-1])
        if remote_dir:
            logger.debug('building_remote_directory_tree_mkdir_p_remote_dir', remote_dir=remote_dir)
            res_mkdir = transport.safe_run(f'mkdir -p {shlex.quote(remote_dir)}')
            if res_mkdir.exited != 0:
                raise ProvisioningError(f'Failed to create target directory {remote_dir}: {res_mkdir.stderr.strip()}')
        logger.debug('transmitting_payload_iteratively_secrets_masked_in_trace')
        b64_temp = f'{remote_dest}.b64'
        q_temp = shlex.quote(b64_temp)
        transport.safe_run(f'(umask 077 && : > {q_temp})')
        try:
            for chunk in b64_chunks:
                res_chunk = transport.safe_run(f"echo '{chunk}' >> {q_temp}", sensitive=True)
                if res_chunk.exited != 0:
                    err_msg = f'Failed to write payload chunk to DUT: {res_chunk.stderr.strip()}'
                    logger.critical('fatal_err_msg', err_msg=err_msg)
                    raise ProvisioningError(err_msg)
                time.sleep(0.05)
            # TODO: EVSE images have no coreutils base64 (only vim-xxd/openssl); fall back to xxd -r -p there.
            res_decode = transport.safe_run(f'(umask 077 && base64 -d {q_temp} > {q_dest})')
            if res_decode.exited != 0:
                err_msg = f'Failed to decode base64 payload on DUT: {res_decode.stderr.strip()}'
                logger.critical('fatal_err_msg', err_msg=err_msg)
                raise ProvisioningError(err_msg)
        finally:
            try:
                transport.safe_run(f'rm -f {q_temp}')
            except Exception:
                pass
        logger.debug('enforcing_strict_permissions_chmod_permissions_remote_dest', permissions=permissions, remote_dest=remote_dest)
        res_chmod = transport.safe_run(f'chmod {q_perm} {q_dest}')
        if res_chmod.exited != 0:
            raise ProvisioningError(f'Failed to enforce permissions on {remote_dest}: {res_chmod.stderr.strip()}')
        logger.debug('[PKI] Requesting remote SHA256 verification hash...')
        remote_hash = transport.safe_run(check_cmd).stdout.strip()
        logger.debug('remote_hash_computed_remote_hash', remote_hash=remote_hash)
        if local_hash != remote_hash:
            logger.critical('fatal_transit_corruption_local_local_hash_remote_remote_hash', local_hash=local_hash, remote_hash=remote_hash)
            logger.debug('zero_leakage_destroying_corrupted_payload_rm_f_remote_dest', remote_dest=remote_dest)
            transport.safe_run(f'rm -f {q_dest}')
            raise ProvisioningError('Cryptographic transit failure. Corrupted payload destroyed on target.')
        logger.info('injection_successful_and_cryptographically_verified_remote_dest', remote_dest=remote_dest)


class PkiPairingValidator:
    """
    Validation Protocol to mathematically prove the public cert matches the private key.
    Belongs in the Test Phase to prevent shipping unauthenticated boards.
    """

    @staticmethod
    def verify_x509_pairing(transport: DutTransport, remote_cert_path: str, remote_key_path: str) -> ValidatorResult:
        """Verifies cryptographic pairing of a certificate and private key on the target."""
        q_cert = shlex.quote(remote_cert_path)
        q_key = shlex.quote(remote_key_path)
        logger.info('verifying_cryptographic_pairing_of_remote_cert_path_and_remote_key_path', remote_cert_path=remote_cert_path, remote_key_path=remote_key_path)
        cmd_cert = f'openssl x509 -noout -pubkey -in {q_cert}'
        logger.debug('extracting_cert_pubkey_cmd_cert', cmd_cert=cmd_cert)
        res_cert = transport.safe_run(cmd_cert)
        cmd_key = f'openssl pkey -pubout -in {q_key}'
        logger.debug('extracting_key_pubkey_cmd_key', cmd_key=cmd_key)
        res_key = transport.safe_run(cmd_key)
        if res_cert.exited != 0 or res_key.exited != 0:
            logger.error('openssl_error_on_dut_cert_exit_exited_key_exit_exited_1', exited=res_cert.exited, exited_1=res_key.exited)
            if res_cert.stderr:
                logger.debug('cert_stderr_val', val=res_cert.stderr.strip())
            if res_key.stderr:
                logger.debug('key_stderr_val', val=res_key.stderr.strip())
            return ValidatorResult(passed=False, error_msg='OpenSSL missing or files unreadable on target.')
        cert_pub = res_cert.stdout.strip()
        key_pub = res_key.stdout.strip()
        if 'BEGIN PUBLIC KEY' not in cert_pub or 'BEGIN PUBLIC KEY' not in key_pub:
            logger.error('openssl_empty_or_invalid_public_key_output')
            return ValidatorResult(passed=False, error_msg='OpenSSL returned empty or invalid public key.')
        if cert_pub != key_pub:
            logger.critical('fatal_pairing_failed_pubkey_mismatch')
            logger.debug('zero_leakage_destroying_mismatched_key_pair_rm_f_remote_cert_path_remote_key_path', remote_cert_path=remote_cert_path, remote_key_path=remote_key_path)
            transport.safe_run(f'rm -f {q_cert} {q_key}')
            return ValidatorResult(passed=False, error_msg='x509 Certificate and Private Key mismatch. Files destroyed.')
        logger.info('[PKI] Cryptographic pairing mathematically proven.')
        return ValidatorResult(passed=True)
