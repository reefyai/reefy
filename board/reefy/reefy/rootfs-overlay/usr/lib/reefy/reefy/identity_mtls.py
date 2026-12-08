"""Crash-safe direct ML-DSA-65 mTLS enrollment and renewal."""
import hashlib
import json
from pathlib import Path
import re
import secrets
import threading
import time
import uuid

from reefy.https_tls import deployment_domain
from reefy.identity_migration import atomic, b64, command, migration_lock, active_bundle, fsync_directory

PROFILE = 'mldsa65-mtls-v1'
DOMAIN = b'reefy-device-mtls-v1\n'
TOKEN_PREFIX = 'rm1.'


def canonical(value):
    return DOMAIN + json.dumps(value, sort_keys=True, separators=(',', ':'),
                               ensure_ascii=True, allow_nan=False).encode('ascii')


def validate_metadata(metadata):
    broker = metadata.get('broker')
    if (not isinstance(broker, dict) or set(broker) != {'host', 'port', 'transport', 'path'}
            or not isinstance(broker.get('host'), str)
            or not re.fullmatch(r'mqtt-pq\.[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?', broker['host'])
            or '..' in broker['host'] or type(broker.get('port')) is not int or broker['port'] != 443
            or broker.get('transport') != 'websockets' or broker.get('path') != '/mqtt'):
        raise ValueError('Invalid PQ broker endpoint')
    return broker


def _key_digest(path):
    public = command(['pkey', '-in', str(path), '-pubout', '-outform', 'DER'])
    return hashlib.sha256(public).hexdigest()


def _sign(key, message, pq):
    if pq:
        return command(['pkeyutl', '-sign', '-rawin', '-inkey', str(key)], data=message)
    return command(['dgst', '-sha256', '-sign', str(key)], data=message)


def _fresh_request(bundle, predecessor, predecessor_pq, control):
    metadata = json.loads((bundle/'metadata.json').read_text())
    now = int(time.time())
    payload = {'profile': PROFILE, 'generation': metadata['generation'],
               'csr': command(['req', '-new', '-key', str(bundle/'device.key'),
                               '-subj', '/O=Reefy/CN=device']).decode(),
               'predecessor_generation': metadata['predecessor_generation'],
               'predecessor_key_digest': _key_digest(predecessor),
               'iat': now, 'exp': now+120, 'jti': secrets.token_hex(16)}
    claims = dict(payload, device_uuid=control.device_uuid, public_id=control.config['MQTT_USER_ID'])
    message = canonical(claims)
    payload['predecessor_signature'] = b64(_sign(predecessor, message, predecessor_pq))
    payload['candidate_signature'] = b64(_sign(bundle/'device.key', message, True))
    atomic(bundle/'request.json', json.dumps(payload, sort_keys=True).encode())
    return payload


def _prepare_bundle(root, control):
    pending = root/'mtls-candidate'
    if pending.exists():
        generation = pending.read_text().strip()
        if not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', generation):
            raise ValueError('Invalid PQ candidate generation')
        _, _, selected = active_bundle(control.client_cert, control.client_key)
        if (selected and selected['profile'] == PROFILE and not selected['needs_activation']
                and selected['generation'] == generation):
            # Older cleanup ordering could leave this already committed marker.
            # It must not pin the next renewal to a superseded predecessor.
            pending.unlink()
            fsync_directory(root)
        else:
            bundle = root/generation
            return bundle, json.loads((bundle/'request.json').read_text())
    cert, key, previous = active_bundle(control.client_cert, control.client_key)
    generation = str(uuid.uuid4())
    bundle = root/generation
    bundle.mkdir(mode=0o700)
    atomic(bundle/'device.key', command(['genpkey', '-algorithm', 'ML-DSA-65']))
    metadata = {'profile': PROFILE, 'generation': generation, 'device_uuid': control.device_uuid,
                'public_id': control.config['MQTT_USER_ID'],
                'predecessor_generation': previous['generation'] if previous else None,
                'predecessor_key': str(key),
                'predecessor_pq': bool(previous and previous['profile'] == PROFILE)}
    atomic(bundle/'metadata.json', json.dumps(metadata, sort_keys=True).encode())
    payload = _fresh_request(bundle, key, metadata['predecessor_pq'], control)
    atomic(pending, generation.encode())
    return bundle, payload


def _one_certificate(value):
    return (isinstance(value, str) and 0 < len(value) <= 16000
            and value.count('-----BEGIN CERTIFICATE-----') == 1
            and value.count('-----END CERTIFICATE-----') == 1)


def _require_mldsa_certificate(path):
    public = command(['x509', '-in', str(path), '-pubkey', '-noout'])
    description = command(['pkey', '-pubin', '-text', '-noout'], data=public).decode()
    if description.splitlines()[0].strip() != 'ML-DSA-65 Public-Key:':
        raise ValueError('Certificate must use ML-DSA-65')
    return public


def install(bundle, issued, control):
    fields = {'generation', 'certificate_pem', 'issuer_chain_pem', 'server_trust_pem', 'broker'}
    metadata = json.loads((bundle/'metadata.json').read_text())
    if set(issued) != fields or issued['generation'] != metadata['generation']:
        raise ValueError('PQ enrollment result mismatch')
    target = validate_metadata(dict(metadata, broker=issued['broker']))
    domain = deployment_domain(control.config.get('MQTT_BROKER'))
    if not domain or target['host'] != 'mqtt-pq.'+domain:
        raise ValueError('PQ endpoint differs from the authenticated deployment')
    for field, name in [('certificate_pem', 'leaf.crt'), ('issuer_chain_pem', 'issuer.crt'),
                        ('server_trust_pem', 'server-trust.crt')]:
        if not _one_certificate(issued[field]):
            raise ValueError('Expected one bounded PQ certificate')
        atomic(bundle/name, issued[field].encode())
        _require_mldsa_certificate(bundle/name)
    command(['verify', '-check_ss_sig', '-CAfile', str(bundle/'server-trust.crt'),
             str(bundle/'server-trust.crt')])
    command(['verify', '-purpose', 'sslclient', '-CAfile', str(bundle/'server-trust.crt'),
             '-untrusted', str(bundle/'issuer.crt'), str(bundle/'leaf.crt')])
    public = _require_mldsa_certificate(bundle/'leaf.crt')
    expected = command(['pkey', '-in', str(bundle/'device.key'), '-pubout'])
    if public != expected:
        raise ValueError('PQ certificate does not match the device-owned key')
    atomic(bundle/'device.crt', (issued['certificate_pem']+issued['issuer_chain_pem']).encode())
    metadata['broker'] = issued['broker']
    atomic(bundle/'metadata.json', json.dumps(metadata, sort_keys=True).encode())
    return metadata


def activation_proof(bundle, control, generation):
    now = int(time.time())
    claims = {'profile': PROFILE, 'generation': generation,
              'public_id': control.config['MQTT_USER_ID'], 'device_uuid': control.device_uuid,
              'aud': 'identity.mtls.activate', 'iat': now, 'exp': now+120, 'jti': secrets.token_hex(16)}
    raw = canonical(claims)
    return TOKEN_PREFIX+b64(raw[len(DOMAIN):])+'.'+b64(_sign(bundle/'device.key', raw, True))


def trial(control, bundle, metadata):
    import paho.mqtt.client as mqtt
    from reefy.mqtt_tls import client_context
    ready = threading.Event()
    result = []
    target = validate_metadata(metadata)
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                         client_id='reefy-mtls-trial-'+control.device_uuid,
                         transport='websockets', reconnect_on_failure=False)
    context = client_context(str(bundle/'server-trust.crt'), str(bundle/'device.crt'),
                             str(bundle/'device.key'), require_pq=True)
    client.tls_set_context(context)
    client.username_pw_set(metadata['public_id'])
    client.ws_set_options(path=target['path'])
    def connected(connection, userdata, flags, reason, properties):
        result.append(reason.value)
        ready.set()
    client.on_connect = connected
    try:
        client.connect(target['host'], target['port'], keepalive=30)
        client.loop_start()
        if not ready.wait(15) or result != [0]:
            raise RuntimeError('PQ candidate broker admission failed')
    finally:
        client.disconnect()
        client.loop_stop()


def needs_migration(certfile, keyfile):
    cert, _, metadata = active_bundle(certfile, keyfile)
    if not metadata or metadata['profile'] != PROFILE or metadata['needs_activation']:
        return True
    # Renew before expiry even while a healthy MQTT connection stays open.
    import subprocess
    result = subprocess.run(['openssl', 'x509', '-checkend', str(30*86400),
                             '-noout', '-in', str(cert)], capture_output=True, timeout=15)
    return result.returncode != 0


def migrate(control):
    root_path = Path(control.client_key).parent
    if Path(control.client_cert).name != 'device.crt' or Path(control.client_key).name != 'device.key':
        return False
    with migration_lock(root_path) as root:
        def request(kind, payload, generation):
            return control._rpc.request({'type': kind, 'type_version': 1,
                'instance_uuid': control.device_uuid,
                'request_id': 'mtls-'+kind.rsplit('.', 1)[-1]+'-'+generation, 'payload': payload})
        intent = root/'mtls-activation-intent'
        if intent.exists():
            generation = intent.read_text().strip()
            _, _, metadata = active_bundle(control.client_cert, control.client_key)
            if not metadata or metadata['profile'] != PROFILE or metadata['generation'] != generation:
                raise ValueError('Incomplete PQ activation intent')
            bundle = Path(metadata['bundle'])
        else:
            if not needs_migration(control.client_cert, control.client_key):
                return False
            bundle, payload = _prepare_bundle(root, control)
            generation = payload['generation']
            response = request('identity.mtls.prepare', payload, generation)
            if 'result' not in response:
                if (payload['exp'] <= int(time.time()) and
                        response.get('error', {}).get('code') == 'insufficient_scope'):
                    previous = json.loads((bundle/'metadata.json').read_text())
                    _fresh_request(bundle, Path(previous['predecessor_key']),
                                   previous['predecessor_pq'], control)
                return False
            metadata = install(bundle, response['result'], control)
            trial(control, bundle, metadata)
            atomic(intent, generation.encode())
        response = request('identity.mtls.activate',
                           {'generation': generation, 'proof': activation_proof(bundle, control, generation)},
                           generation)
        if response.get('result') != {'generation': generation, 'activated': True}:
            return False
        atomic(root/'active', generation.encode())
        (root/'mtls-candidate').unlink(missing_ok=True)
        fsync_directory(root)
        intent.unlink()
        fsync_directory(root)
        return True



def _image_policy_entries(path):
    """Read bounded policy entries in place, never unpack the rootfs into RAM."""
    wanted = {'usr/share/reefy/compatibility.json', 'etc/reefy-mtls-policy',
              'etc/reefy-bootstrap-policy'}
    entries = {}
    import struct
    with Path(path).open('rb') as source:
        size = source.seek(0, 2)
        def read(offset, count):
            if offset < 0 or count < 0 or offset+count > size:
                raise ValueError('Truncated firmware image')
            source.seek(offset)
            value = source.read(count)
            if len(value) != count:
                raise ValueError('Truncated firmware image')
            return value
        if read(0, 2) != b'MZ':
            raise ValueError('Expected a firmware PE image')
        pe = struct.unpack('<I', read(0x3c, 4))[0]
        if read(pe, 4) != b'PE\0\0':
            raise ValueError('Expected a firmware PE header')
        coff = read(pe+4, 20)
        count = struct.unpack_from('<H', coff, 2)[0]
        optional_size = struct.unpack_from('<H', coff, 16)[0]
        if not 1 <= count <= 96:
            raise ValueError('Invalid firmware section count')
        initrd = None
        for index in range(count):
            section = read(pe+24+optional_size+index*40, 40)
            if section[:8].rstrip(b'\0') == b'.initrd':
                actual, _, raw_size, offset = struct.unpack_from('<IIII', section, 8)
                if initrd or not 0 < actual <= raw_size or offset+raw_size > size:
                    raise ValueError('Invalid firmware initramfs section')
                initrd = offset, actual
        if not initrd:
            raise ValueError('Missing firmware initramfs')
        base, length = initrd
        position = 0
        for _ in range(10000):
            if position+110 > length:
                break
            header = read(base+position, 110)
            if header[:6] != b'070701':
                raise ValueError('Unsupported firmware initramfs')
            file_size = int(header[54:62], 16)
            name_size = int(header[94:102], 16)
            if not 1 < name_size <= 4096:
                raise ValueError('Invalid initramfs entry')
            data = (position+110+name_size+3) & ~3
            if data+file_size > length:
                raise ValueError('Truncated initramfs entry')
            name = read(base+position+110, name_size)
            if name == b'TRAILER!!!\0':
                break
            for selected in wanted:
                if name in ((selected+'\0').encode(), ('./'+selected+'\0').encode()):
                    if selected in entries or file_size > 65536:
                        raise ValueError('Duplicate or oversized firmware policy')
                    entries[selected] = read(base+data, file_size)
            position = (data+file_size+3) & ~3
        else:
            raise ValueError('Firmware policy archive exceeds entry bound')
    return entries


def _image_policy(path, *, marker='etc/reefy-mtls-policy', profile=PROFILE):
    from reefy.compatibility import boot_policy_files, crypto_profiles
    entries = _image_policy_entries(path)
    declaration = entries.get('usr/share/reefy/compatibility.json')
    if declaration is not None:
        manifest = json.loads(declaration)
        profiles = crypto_profiles(manifest)
        expected = boot_policy_files(manifest)
        for name in ('etc/reefy-mtls-policy', 'etc/reefy-bootstrap-policy'):
            if entries.get(name) != expected.get(name):
                raise ValueError('Firmware capability and generated policy disagree')
        return profile in profiles
    # Previously qualified images expose only their original boot markers.
    return entries.get(marker) == (profile+'\n').encode()


def ensure_update_compatible(path, *, certfile='/mnt/reefy-data/state/device.crt',
                             keyfile='/mnt/reefy-data/state/device.key'):
    from reefy.bootstrap_identity import ensure_image_compatible
    ensure_image_compatible(path)
    _, _, current = active_bundle(certfile, keyfile)
    if current and current['profile'] == PROFILE and not _image_policy(path):
        raise ValueError('Firmware cannot preserve the active post-quantum identity')
