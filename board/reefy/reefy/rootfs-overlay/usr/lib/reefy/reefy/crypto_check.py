"""Read-only crypto diagnostics. Report observed evidence, never inferred security."""
import argparse
from datetime import datetime, timezone
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import ssl
import subprocess
import sys
import textwrap
import threading

from reefy import https_tls, tls_policy
from reefy.identity_migration import active_bundle

STATE = Path('/mnt/reefy-data/state')
CONFIG_PATHS = (STATE/'mqtt.conf', Path('/mnt/reefy/mqtt/mqtt.conf'))
DIRECT_PROFILE = 'mldsa65-mtls-v1'
METRICS = {kind: tuple('wireguard_handshake_'+prefix+role+'_completed'
                      for role in ('initiator', 'responder'))
           for kind, prefix in (('hybrid', 'hybrid_'), ('classical', ''))}


class Unavailable(Exception):
    """Required evidence could not be collected; no raw command errors escape."""


class CheckFailed(Exception):
    """A cryptographic check completed and rejected its input."""


def command(arguments, data=None):
    try:
        result = subprocess.run(arguments, input=data, capture_output=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise Unavailable('Required tool unavailable or timed out') from error
    if result.returncode:
        if arguments[0] == 'openssl':
            raise CheckFailed('Certificate or key verification failed')
        raise Unavailable('Required tool did not complete successfully')
    return result.stdout


def row(name, status, message, **facts):
    return dict(name=name, status=status, message=message, facts=facts)


def load_config():
    for path in CONFIG_PATHS:
        if path.exists():
            return dict((key.strip(), value.strip().strip('\"\''))
                        for line in path.read_text().splitlines()
                        if line.strip() and not line.lstrip().startswith('#') and '=' in line
                        for key, value in [line.split('=', 1)])
    return {}


def credentials(config):
    cert = Path(config.get('MQTT_DEVICE_CERT', str(STATE/'device.crt')))
    key = Path(config.get('MQTT_DEVICE_KEY', str(STATE/'device.key')))
    if not cert.exists() or not key.exists():
        cert = Path(config.get('MQTT_CLIENT_CERT', '/mnt/reefy/mqtt/bootstrap.crt'))
        key = Path(config.get('MQTT_CLIENT_KEY', '/mnt/reefy/mqtt/bootstrap.key'))
        mode = 'bootstrap'
    else:
        mode = 'device'
    from reefy.bootstrap_identity import selected
    chosen = selected(cert,key) if mode == 'bootstrap' else None
    cert, key, metadata = chosen or active_bundle(cert,key)
    return cert, key, metadata, mode


def certificate_facts(pem):
    text = command(['openssl', 'x509', '-noout', '-text', '-dates'], pem).decode()
    def field(pattern):
        match = re.search(pattern, text)
        if not match:
            raise Unavailable('Certificate details unavailable')
        return match.group(1).strip()
    algorithm = field(r'Public Key Algorithm:\s*([^\n]+)')
    signature = field(r'Signature Algorithm:\s*([^\n]+)')
    # OpenSSL dates use a fixed English format, independently of the local timezone.
    dates = {}
    for label in ('notBefore', 'notAfter'):
        match = re.search(r'^'+label+r'=(.+)$', text, re.MULTILINE)
        if not match:
            raise Unavailable('Certificate validity dates unavailable')
        dates[label] = datetime.strptime(match.group(1), '%b %d %H:%M:%S %Y %Z').replace(tzinfo=timezone.utc)
    now = datetime.now(timezone.utc)
    return dict(public_key=algorithm, signature=signature,
                valid_now=dates['notBefore'] <= now < dates['notAfter'],
                expires=dates['notAfter'].strftime('%Y-%m-%d'),
                days_remaining=int((dates['notAfter']-now).total_seconds()//86400))


def inspect_identity(config):
    cert, key, metadata, mode = credentials(config)
    if not cert.exists() or not key.exists():
        return row('mqtt_certificate', 'INCOMPLETE', 'MQTT credentials are not configured')
    facts = certificate_facts(cert.read_bytes())
    public = command(['openssl', 'x509', '-pubkey', '-noout'], cert.read_bytes())
    public = command(['openssl', 'pkey', '-pubin', '-outform', 'DER'], public)
    private_public = command(['openssl', 'pkey', '-in', str(key), '-passin', 'pass:', '-pubout', '-outform', 'DER'])
    facts.update(key_matches=public == private_public, mode=mode,
                 profile=metadata['profile'] if metadata else 'legacy',
                 activation_complete=not bool(metadata and metadata.get('needs_activation')))
    if not facts['valid_now'] or not facts['key_matches']:
        return row('mqtt_certificate', 'FAIL', 'Active MQTT certificate is invalid or its key does not match', **facts)
    if not facts['activation_complete']:
        return row('mqtt_certificate', 'INCOMPLETE', 'MQTT identity activation is still pending', **facts)
    if metadata and metadata['profile'] in (DIRECT_PROFILE,'mldsa65-bootstrap-v1'):
        bundle = Path(metadata['bundle'])
        chain = [certificate_facts((bundle/name).read_bytes())
                 for name in ('issuer.crt', 'server-trust.crt')]
        facts['chain'] = chain
        if any(item['public_key'] != 'ML-DSA-65' or item['signature'] != 'ML-DSA-65'
               or not item['valid_now'] for item in [facts]+chain):
            return row('mqtt_certificate', 'FAIL', 'Active MQTT chain does not meet ML-DSA-65 policy', **facts)
        command(['openssl', 'verify', '-check_ss_sig', '-CAfile', str(bundle/'server-trust.crt'),
                 str(bundle/'server-trust.crt')])
        command(['openssl', 'verify', '-purpose', 'sslclient', '-CAfile', str(bundle/'server-trust.crt'),
                 '-untrusted', str(bundle/'issuer.crt'), str(cert)])
        facts['installed_chain_verified'] = True
        return row('mqtt_certificate', 'PASS', 'Active ML-DSA-65 certificate and chain verified; expires '+facts['expires'], **facts)
    return row('mqtt_certificate', 'INCOMPLETE',
               'Active certificate uses '+facts['public_key']+'; direct post-quantum mTLS is not active', **facts)


def tls_facts(stream):
    if not isinstance(stream, ssl.SSLSocket):
        stream = stream._socket  # Paho WebSocket wrapper.
    observer = getattr(stream._sslobj, '_get_negotiated_group', None)
    if not callable(observer):
        raise Unavailable('Firmware cannot report the negotiated key exchange')
    peer = certificate_facts(ssl.DER_cert_to_PEM_cert(stream.getpeercert(binary_form=True)).encode())
    return dict(protocol=stream.version(), group=observer(), cipher=stream.cipher()[0],
                server_certificate=peer, certificate_and_hostname_verified=True)


def strong_transport(facts):
    return (facts['protocol'] == 'TLSv1.3' and facts['group'] == tls_policy.HYBRID_GROUP
            and facts['cipher'] in tls_policy.CIPHERSUITES.split(':'))


def mqtt_connection(config, metadata, *, negative=None):
    import paho.mqtt.client as mqtt
    from reefy.mqtt_tls import configure_client, connect_client, client_context
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                         client_id='reefy-crypto-check-'+secrets.token_hex(12),
                         transport=config.get('MQTT_TRANSPORT', 'websockets'),
                         reconnect_on_failure=False)
    client.connect_timeout = 15
    cert, key, _, _ = credentials(config)
    if negative:
        bundle = Path(metadata['bundle'])
        if negative == 'missing_certificate':
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.load_verify_locations(str(bundle/'server-trust.crt'))
            tls_policy.require_hybrid(context, mldsa=True)
        else:
            context = client_context(str(bundle/'server-trust.crt'), str(cert), str(key), require_pq=True)
            context._set_groups('X25519')
        client.tls_set_context(context)
        client._reefy_mqtt_endpoint = metadata['broker']
        client.username_pw_set(metadata['public_id'])
    else:
        # Resolve through the same production credential selector and TLS policy.
        device_cert = config.get('MQTT_DEVICE_CERT', str(STATE/'device.crt'))
        device_key = config.get('MQTT_DEVICE_KEY', str(STATE/'device.key'))
        if not Path(device_cert).exists() or not Path(device_key).exists():
            device_cert = config.get('MQTT_CLIENT_CERT','/mnt/reefy/mqtt/bootstrap.crt')
            device_key = config.get('MQTT_CLIENT_KEY','/mnt/reefy/mqtt/bootstrap.key')
        configure_client(client, config.get('MQTT_CA_CERT', '/mnt/reefy/mqtt/ca.crt'), device_cert, device_key)
    if config.get('MQTT_TRANSPORT', 'websockets') == 'websockets':
        client.ws_set_options(path=config.get('MQTT_WS_PATH', '/mqtt'))
    ready = threading.Event()
    accepted = []
    client.on_connect = lambda c, u, f, reason, props: (accepted.append(reason.value), ready.set())
    try:
        connect_client(client, config['MQTT_BROKER'], int(config.get('MQTT_PORT', '443')), keepalive=15)
        client.loop_start()
        if not ready.wait(15):
            raise Unavailable('No MQTT admission response within 15 seconds')
        if accepted != [0]:
            raise CheckFailed('MQTT authentication refused')
        return tls_facts(client.socket())
    finally:
        try:
            client.disconnect()
        finally:
            client.loop_stop()


def inspect_mqtt(config):
    _, _, metadata, _ = credentials(config)
    facts = mqtt_connection(config, metadata)
    if not strong_transport(facts):
        return row('mqtt_connection', 'FAIL', 'MQTT connection did not negotiate the required hybrid encryption', **facts)
    if not metadata or metadata['profile'] not in (DIRECT_PROFILE,'mldsa65-bootstrap-v1'):
        return row('mqtt_connection', 'INCOMPLETE', 'Connected, but direct ML-DSA-65 mTLS is not active', **facts)
    server = facts['server_certificate']
    if server['public_key'] != 'ML-DSA-65' or server['signature'] != 'ML-DSA-65':
        return row('mqtt_connection', 'FAIL', 'Broker certificate is not ML-DSA-65', **facts)
    for negative in ('missing_certificate', 'classical_group'):
        try:
            mqtt_connection(config, metadata, negative=negative)
        except ssl.SSLCertVerificationError:
            raise
        except ssl.SSLError as error:
            if getattr(error, 'reason', None) not in (
                    'TLSV13_ALERT_CERTIFICATE_REQUIRED', 'SSLV3_ALERT_HANDSHAKE_FAILURE',
                    'SSLV3_ALERT_BAD_CERTIFICATE', 'TLSV1_ALERT_UNKNOWN_CA',
                    'SSLV3_ALERT_ILLEGAL_PARAMETER', 'TLSV1_ALERT_INSUFFICIENT_SECURITY'):
                raise Unavailable('No conclusive TLS policy refusal') from error
            facts[negative+'_refused'] = True
        else:
            return row('mqtt_connection', 'FAIL', 'Broker accepted a connection without the required '+negative.replace('_', ' '), **facts)
    return row('mqtt_connection', 'PASS',
               'ML-DSA-65 mutual TLS; TLS 1.3 + X25519MLKEM768; missing certificate and classical key exchange refused', **facts)


def inspect_https(config):
    domain = https_tls.deployment_domain(config.get('MQTT_BROKER'))
    if not domain:
        return row('reefy_https', 'INCOMPLETE', 'Reefy HTTPS endpoint is not configured')
    context = tls_policy.require_hybrid(ssl.create_default_context())
    connection = http.client.HTTPSConnection(domain, context=context, timeout=15)
    try:
        connection.connect()
        facts = tls_facts(connection.sock)
        connection.request('GET', '/health', headers={'User-Agent': 'reefy-crypto-check/1'})
        response = connection.getresponse()
        facts['http_status'] = response.status
        response.read(4096)
    finally:
        connection.close()
    facts.update(scope='device-to-https-edge', origin_connection='not_tested',
                 public_certificate_chain_pq='not_tested')
    if not strong_transport(facts) or facts['http_status'] != 200:
        return row('reefy_https', 'FAIL', 'Reefy HTTPS did not pass the hybrid transport and health checks', **facts)
    authentication = ('ML-DSA-65 leaf certificate; full chain PQ status not checked'
                      if facts['server_certificate']['public_key'] == 'ML-DSA-65'
                      else 'classical certificate authentication')
    return row('reefy_https', 'PASS',
               'Device-to-edge TLS 1.3 + X25519MLKEM768; '+authentication+'. CDN-to-origin is not checked', **facts)


def tailscale_metrics():
    text = command(['tailscale', 'debug', 'metrics']).decode()
    values = {}
    for line in text.splitlines():
        fields = line.split()
        if len(fields) == 2 and not line.startswith('#'):
            values[fields[0]] = float(fields[1])
    if any(name not in values for names in METRICS.values() for name in names):
        raise Unavailable('Tailscale handshake metrics unavailable')
    return {kind: int(sum(values[name] for name in names)) for kind, names in METRICS.items()}


def selected_peer(status, peer):
    for item in (status.get('Peer') or {}).values():
        names = [item.get('HostName', ''), item.get('DNSName', '')]
        if (peer.lower().rstrip('.') in [name.lower().rstrip('.') for name in names]
                or peer in item.get('TailscaleIPs', [])):
            return item
    raise Unavailable('Selected peer is not in the current Tailscale status')


def inspect_tailscale(peer=None):
    version = command(['tailscale', 'version']).decode().splitlines()[0].strip()
    status = json.loads(command(['tailscale', 'status', '--json']))
    facts = dict(version=version, daemon_state=status.get('BackendState', 'Unknown'))
    if facts['daemon_state'] != 'Running':
        return row('tailscale', 'INCOMPLETE', 'Tailscale is not connected; no hybrid session can be verified', **facts)
    before = tailscale_metrics()
    facts.update(completed_handshakes=before, counter_scope='daemon_lifetime_all_peers', peer_probe_requested=bool(peer))
    if peer:
        # Bound the peer's snapshot inside the counter observation window.
        selected_before = selected_peer(json.loads(command(['tailscale', 'status', '--json'])), peer)
        # TSMP crosses the encrypted WireGuard path; ordinary discovery ping does not.
        command(['tailscale', 'ping', '--tsmp', '--c', '1', '--timeout=15s', peer])
        selected_after = selected_peer(json.loads(command(['tailscale', 'status', '--json'])), peer)
        after = tailscale_metrics()
        delta = {kind: after[kind]-before[kind] for kind in METRICS}
        fresh = (selected_after.get('LastHandshake') not in (None, '', '0001-01-01T00:00:00Z')
                 and selected_after.get('LastHandshake') != selected_before.get('LastHandshake'))
        transferred = (selected_after.get('RxBytes', 0) > selected_before.get('RxBytes', 0)
                       and selected_after.get('TxBytes', 0) > selected_before.get('TxBytes', 0))
        facts.update(encrypted_peer_probe_succeeded=True, handshake_delta=delta,
                     selected_peer_fresh_handshake=fresh, selected_peer_traffic_increased=transferred)
        if any(value < 0 for value in delta.values()):
            return row('tailscale', 'INCOMPLETE', 'Tailscale counters reset during the probe; rerun the check', **facts)
        if delta['classical'] > 0:
            return row('tailscale', 'FAIL', 'A classical handshake occurred during the encrypted peer probe', **facts)
        if fresh and transferred and delta['hybrid'] > 0:
            return row('tailscale', 'PASS',
                       'Encrypted peer traffic and a fresh handshake verified; only hybrid handshakes completed during the probe', **facts)
        return row('tailscale', 'INCOMPLETE',
                   'Encrypted peer traffic succeeded, but no fresh hybrid handshake was proved. An existing session may have been reused', **facts)
    if before['hybrid']:
        return row('tailscale', 'PASS',
                   'Completed hybrid handshakes observed ('+str(before['hybrid'])+'); historical aggregate evidence, not a fresh peer test', **facts)
    return row('tailscale', 'INCOMPLETE',
               'No completed hybrid handshakes recorded. Idle peers can have zero counters; use --peer for encrypted test traffic', **facts)


def inspect_runtime():
    policy = all(callable(getattr(ssl.SSLContext, name, None))
                 for name in ('_set_groups', '_set_ciphersuites', '_set_signature_algorithms'))
    facts = dict(openssl=ssl.OPENSSL_VERSION, hybrid_policy_bindings=policy)
    try:
        release = dict(line.split('=', 1) for line in Path('/etc/os-release').read_text().splitlines()
                       if '=' in line and not line.startswith('#'))
        facts['firmware_version'] = release.get('IMAGE_VERSION', 'unknown').strip('\"\'')
        facts['firmware_build_id'] = release.get('REEFY_BUILD_ID', 'unknown').strip('\"\'')
    except OSError:
        facts['firmware_version'] = facts['firmware_build_id'] = 'unknown'
    if not policy:
        return row('runtime', 'FAIL', 'Firmware lacks the required post-quantum TLS bindings', **facts)
    return row('runtime', 'PASS', 'Firmware '+facts['firmware_version']+'; '+ssl.OPENSSL_VERSION+
               '; strict hybrid TLS policy available', **facts)


def collect(local_only=False, peer=None):
    checks = []
    def check(name, function, *args):
        try:
            checks.append(function(*args))
        except ssl.SSLError:
            checks.append(row(name, 'FAIL', 'TLS certificate validation or handshake failed'))
        except CheckFailed:
            checks.append(row(name, 'FAIL', 'MQTT admission, certificate, trust chain or private-key match check failed'))
        except PermissionError:
            checks.append(row(name, 'INCOMPLETE', 'Permission denied; run with sudo to inspect device credentials'))
        except (Unavailable, OSError, ValueError, KeyError, RuntimeError, ImportError,
                AttributeError, IndexError, TypeError, OverflowError):
            checks.append(row(name, 'INCOMPLETE', 'Could not collect evidence; check configuration, connectivity and installed tools'))
    check('runtime', inspect_runtime)
    try:
        config = load_config()
    except OSError:
        config = {}
    check('mqtt_certificate', inspect_identity, config)
    if local_only:
        checks.extend(row(name, 'NOT_TESTED', 'Network probe skipped by --local-only')
                      for name in ('mqtt_connection', 'reefy_https'))
    elif not config.get('MQTT_BROKER'):
        checks.extend(row(name, 'INCOMPLETE', 'MQTT configuration is unavailable')
                      for name in ('mqtt_connection', 'reefy_https'))
    else:
        check('mqtt_connection', inspect_mqtt, config)
        check('reefy_https', inspect_https, config)
    check('tailscale', inspect_tailscale, peer)
    status = ('FAIL' if any(c['status'] == 'FAIL' for c in checks)
              else 'INCOMPLETE' if any(c['status'] in ('INCOMPLETE', 'NOT_TESTED') for c in checks) else 'PASS')
    return dict(schema_version=1, status=status, checks=checks,
                scope='Device MQTT, device-to-edge Reefy HTTPS and local Tailscale evidence. Not a whole-system security certification.')


def colour_supported(stream):
    return (stream.isatty() and os.environ.get('TERM', '') not in ('', 'dumb')
            and 'NO_COLOR' not in os.environ)


def summary_lines(check):
    """Compact observations; the JSON report retains the complete evidence."""
    facts = check['facts']
    if check['status'] != 'PASS' or not facts:
        return [check['message']]
    name = check['name']
    if name == 'runtime':
        openssl = ' '.join(facts.get('openssl', 'unknown').split()[:2])
        return ['FW '+facts.get('firmware_version', 'unknown')+'; '+openssl+'; hybrid TLS']
    if name == 'mqtt_certificate':
        return [facts['public_key']+'; key/chain OK; expires '+facts['expires']]
    if name in ('mqtt_connection', 'reefy_https'):
        cipher = {'TLS_AES_256_GCM_SHA384': 'AES-256-GCM',
                  'TLS_CHACHA20_POLY1305_SHA256': 'ChaCha20-Poly1305'}.get(facts['cipher'], facts['cipher'])
        transport = facts['protocol'].replace('TLSv', 'TLS ')+' / '+facts['group']+' / '+cipher
        if name == 'mqtt_connection':
            return [transport, 'mTLS; missing cert/classical KEX rejected']
        public_key = facts['server_certificate']['public_key']
        authentication = ('ML-DSA-65 leaf; full chain PQ not checked' if public_key == 'ML-DSA-65'
                          else ('RSA' if public_key == 'rsaEncryption' else public_key)+' auth (classical)')
        return [transport, authentication+'; CA/hostname verified']
    if name == 'tailscale':
        counts = facts['completed_handshakes']
        if facts.get('peer_probe_requested'):
            return [facts['version']+'; fresh hybrid peer handshake verified']
        return [facts['version']+'; '+facts['daemon_state']+'; '+str(counts['hybrid'])+
                ' hybrid, '+str(counts['classical'])+' classical (recorded)']
    return [check['message']]


def render(report, *, colour=False, width=80):
    titles = dict(runtime='Runtime', mqtt_certificate='MQTT cert',
                  mqtt_connection='MQTT', reefy_https='Reefy HTTPS', tailscale='Tailscale')
    width = max(44, min(width, 100))
    codes = dict(PASS='32', FAIL='31', INCOMPLETE='33', NOT_TESTED='36')
    def paint(value, code):
        return '\033['+code+'m'+value+'\033[0m' if colour else value
    lines = [paint('Reefy crypto check', '1'), '-'*width]
    for check in report['checks']:
        title, status = titles[check['name']], '['+check['status']+']'
        stacked = width < 76
        prefix_length = 4 if stacked else 30
        details = []
        for value in summary_lines(check):
            details.extend(textwrap.wrap(value, width=width-prefix_length, break_on_hyphens=False))
        if len(details) > 2:
            details = details[:2]
            details[-1] = details[-1][:width-prefix_length-3].rstrip()+'...'
        if stacked:
            lines.append('  '+paint(title, '1')+' '*max(2, width-len(title)-len(status)-2)+paint(status, codes[check['status']]))
            lines.extend('    '+value for value in details)
        else:
            prefix = '  '+paint(title.ljust(12), '1')+'  '+paint(status.ljust(12), codes[check['status']])+'  '
            lines.append(prefix+details[0])
            lines.extend(' '*prefix_length+value for value in details[1:])
    counts = {name: sum(check['status'] == name for check in report['checks']) for name in codes}
    lines.extend(['-'*width, 'Result: '+paint(report['status'], codes[report['status']])])
    lines.extend(textwrap.wrap(str(counts['PASS'])+' passed, '+str(counts['FAIL'])+' failed, '+
                               str(counts['INCOMPLETE'])+' incomplete, '+str(counts['NOT_TESTED'])+' skipped', width=width))
    return '\n'.join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description='Check active device crypto without changing configuration or credentials.')
    parser.add_argument('--json', action='store_true', help='print the version 1 JSON report')
    parser.add_argument('--local-only', action='store_true', help='skip MQTT, HTTPS and peer network probes')
    parser.add_argument('--peer', metavar='TAILSCALE-IP-OR-NAME', help='test encrypted traffic to an operator-selected Tailscale peer')
    args = parser.parse_args(argv)
    if args.local_only and args.peer:
        parser.error('--peer cannot be combined with --local-only')
    if args.peer and (args.peer.startswith('-') or any(c.isspace() or ord(c) < 32 for c in args.peer)):
        parser.error('--peer requires one Tailscale IP or name')
    report = collect(args.local_only, args.peer)
    print(json.dumps(report, indent=2) if args.json else render(
        report, colour=colour_supported(sys.stdout), width=shutil.get_terminal_size((80, 24)).columns))
    return {'PASS': 0, 'FAIL': 1, 'INCOMPLETE': 2}[report['status']]
