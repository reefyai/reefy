"""Device-owned HTTPS re-enrollment with pinned ML-DSA response authentication."""
import hashlib
import json
from pathlib import Path
import tempfile
import subprocess
import urllib.error
import urllib.request

from reefy import https_tls, identity_mtls
from reefy.identity_migration import active_bundle, atomic, b64, command, fsync_directory, migration_lock

PROFILE = 'mldsa65-recovery-v1'
PROOF_DOMAIN = b'reefy-device-identity-recovery-v1\n'
RESPONSE_DOMAIN = b'reefy-device-identity-response-v1\n'
MAX_RESPONSE_BYTES = 128*1024


class RecoveryError(RuntimeError):
    def __init__(self, status=None):
        super().__init__('Device identity recovery was not authorized or available')
        self.status = status


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True,
                      allow_nan=False).encode('ascii')


def _decode(value):
    import base64
    if not isinstance(value, str) or not 0 < len(value) <= 16000:
        raise RecoveryError()
    return base64.b64decode(value+'='*(-len(value)%4), altchars=b'-_', validate=True)


def verify_response(operation, request, envelope, trust, domain, *, response_domain=RESPONSE_DOMAIN, audience='identity.recovery.'):
    if (not isinstance(envelope, dict) or set(envelope) != {'result', 'server_certificate_pem', 'signature'}
            or not isinstance(envelope['result'], dict)
            or not isinstance(envelope['server_certificate_pem'], str)
            or not 0 < len(envelope['server_certificate_pem']) <= 16000
            or envelope['server_certificate_pem'].count('-----BEGIN CERTIFICATE-----') != 1):
        raise RecoveryError()
    message = response_domain+canonical(dict(aud=audience+operation,
        request_sha256=hashlib.sha256(canonical(request)).hexdigest(), result=envelope['result']))
    with tempfile.TemporaryDirectory(prefix='reefy-recovery-verify-') as directory:
        root = Path(directory)
        certificate = root/'server.crt'
        certificate.write_text(envelope['server_certificate_pem'])
        public = identity_mtls._require_mldsa_certificate(certificate)
        identity_mtls._require_mldsa_certificate(trust)
        command(['verify', '-check_ss_sig', '-purpose', 'sslserver', '-verify_hostname', domain,
                 '-CAfile', str(trust), str(certificate)])
        description = command(['x509', '-in', str(certificate), '-noout', '-text']).decode()
        if 'CA:TRUE' in description or 'TLS Web Server Authentication' not in description:
            raise RecoveryError()
        (root/'server.pub').write_bytes(public)
        (root/'signature').write_bytes(_decode(envelope['signature']))
        command(['pkeyutl', '-verify', '-pubin', '-inkey', str(root/'server.pub'),
                 '-sigfile', str(root/'signature'), '-rawin'], data=message)
    return envelope['result']


def _post(control, operation, request, trust):
    domain = https_tls.deployment_domain(control.config.get('MQTT_BROKER'))
    if not domain:
        raise RecoveryError()
    url = 'https://'+domain+'/api/v1/device-identity/'+operation
    message = urllib.request.Request(url, data=canonical(request), method='POST',
        headers={'Content-Type': 'application/json', 'Accept': 'application/json',
                 'User-Agent': 'reefy-device-identity/1'})
    try:
        with https_tls.open_url(message, timeout=30, domain=domain, allow_redirects=False) as response:
            if response.status != 200:
                raise RecoveryError(response.status)
            body = response.read(MAX_RESPONSE_BYTES+1)
        if len(body) > MAX_RESPONSE_BYTES:
            raise RecoveryError()
        envelope = json.loads(body)
        verify_response(operation, request, envelope, trust, domain)
        return envelope
    except urllib.error.HTTPError as error:
        raise RecoveryError(error.code) from None


def _challenge(control, metadata, operation, trust, csr=None):
    request = dict(profile=PROFILE, operation=operation, device_uuid=control.device_uuid,
        predecessor_generation=metadata['predecessor_generation'], generation=metadata['generation'],
        csr_sha256=hashlib.sha256(csr.encode()).hexdigest() if csr is not None else None)
    envelope = _post(control, 'challenge', request, trust)
    result = envelope['result']
    fields = set(request) | {'deployment', 'public_id', 'iat', 'exp', 'jti'}
    if (set(result) != fields or any(result.get(k) != value for k, value in request.items())
            or result['deployment'] != https_tls.deployment_domain(control.config['MQTT_BROKER'])
            or result['public_id'] != control.config['MQTT_USER_ID']
            or type(result['iat']) is not int or type(result['exp']) is not int
            or result['exp']-result['iat'] != 300):
        raise RecoveryError()
    return envelope


def _signature(key, challenge):
    return b64(command(['pkeyutl', '-sign', '-rawin', '-inkey', str(key)],
                       data=PROOF_DOMAIN+canonical(challenge['result'])))


def _activate(control, bundle, metadata, trust):
    challenge = _challenge(control, metadata, 'activate', trust)
    request = dict(challenge=challenge, candidate_signature=_signature(bundle/'device.key', challenge))
    result = _post(control, 'activate', request, trust)['result']
    if (set(result) != {'generation', 'activated'} or result['generation'] != metadata['generation']
            or result['activated'] is not True):
        raise RecoveryError()


def _finish(root, generation):
    atomic(root/'active', generation.encode())
    # Retire the candidate marker durably before dropping recovery intent.
    (root/'mtls-candidate').unlink(missing_ok=True)
    fsync_directory(root)
    (root/'mtls-activation-intent').unlink(missing_ok=True)
    fsync_directory(root)


def renew(control):
    """Use HTTPS without requiring the old MQTT session or certificate validity."""
    if Path(control.client_cert).name != 'device.crt' or Path(control.client_key).name != 'device.key':
        return False
    with migration_lock(Path(control.client_key).parent) as root:
        cert, _, selected = active_bundle(control.client_cert, control.client_key)
        if not selected or selected['profile'] != identity_mtls.PROFILE:
            return False
        intent = root/'mtls-activation-intent'
        if intent.exists():
            bundle = Path(selected['bundle'])
            try:
                _activate(control, bundle, selected, bundle/'server-trust.crt')
            except RecoveryError as error:
                if error.status != 403:
                    raise
                # An unactivated candidate can expire while the device is off.
                # Only the retained predecessor may authorize its reissuance.
                expiry = subprocess.run(['openssl', 'x509', '-checkend', '0', '-noout', '-in', str(cert)],
                                        capture_output=True, timeout=15)
                if expiry.returncode == 0:
                    raise
            else:
                _finish(root, selected['generation'])
                return True
        elif not identity_mtls.needs_migration(control.client_cert, control.client_key):
            return False
        bundle, old_request = identity_mtls._prepare_bundle(root, control)
        metadata = json.loads((bundle/'metadata.json').read_text())
        previous = metadata['predecessor_generation']
        if not previous or not metadata['predecessor_pq']:
            raise RecoveryError()
        trust = root/previous/'server-trust.crt'
        csr = old_request['csr']  # Keep the exact CSR across nonce/HTTP retries.
        challenge = _challenge(control, metadata, 'prepare', trust, csr)
        request = dict(challenge=challenge, csr=csr,
            predecessor_signature=_signature(Path(metadata['predecessor_key']), challenge),
            candidate_signature=_signature(bundle/'device.key', challenge))
        result = _post(control, 'prepare', request, trust)['result']
        incoming = result.get('server_trust_pem')
        if (not identity_mtls._one_certificate(incoming)
                or command(['x509', '-outform', 'DER'], data=incoming.encode())
                   != command(['x509', '-in', str(trust), '-outform', 'DER'])):
            raise RecoveryError()
        metadata = identity_mtls.install(bundle, result, control)
        identity_mtls.trial(control, bundle, metadata)
        atomic(intent, metadata['generation'].encode())
        _activate(control, bundle, metadata, bundle/'server-trust.crt')
        _finish(root, metadata['generation'])
        return True
