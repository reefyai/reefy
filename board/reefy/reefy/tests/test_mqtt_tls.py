"""Real TLS and Paho regression; run separately after installing test dependencies.

The local broker is a synthetic MQTT 3.1.1 peer. Actual EMQX compatibility
and device lifecycle coverage belong to the service E2E runner.
"""
import ast
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import importlib.machinery
import importlib.util
import os
from pathlib import Path
import socket
import ssl
import tempfile
import threading
import unittest

import _bootstrap

try:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
    import paho.mqtt.client as mqtt
    REAL_DEPS = bool(getattr(mqtt, '__file__', None))
except ImportError:
    REAL_DEPS = False

ROOT = Path(os.environ.get('REEFY_TLS_SOURCE_ROOT',
    str(Path(__file__).resolve().parents[1] / 'rootfs-overlay')))


def terminal_module():
    loader = importlib.machinery.SourceFileLoader(
        'tls_terminal', str(ROOT / 'usr/bin/reefy-terminal-bridge'))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


@unittest.skipUnless(REAL_DEPS, 'dedicated real MQTT TLS CI step requires Paho and cryptography')
class MQTTTLS(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        cls.root = Path(cls.temporary.name)
        cls.bridge = terminal_module()
        now = datetime.now(timezone.utc)

        def issue(name, issuer=None, *, server=False, expired=False):
            key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
            authority, signing_key = issuer if issuer else (None, key)
            builder = (x509.CertificateBuilder().subject_name(subject)
                       .issuer_name(authority.subject if authority else subject)
                       .public_key(key.public_key()).serial_number(x509.random_serial_number())
                       .not_valid_before(now - timedelta(days=2))
                       .not_valid_after(now + timedelta(days=-1 if expired else 2))
                       .add_extension(x509.BasicConstraints(ca=issuer is None, path_length=None), True))
            if issuer:
                builder = builder.add_extension(x509.ExtendedKeyUsage([
                    ExtendedKeyUsageOID.SERVER_AUTH if server else ExtendedKeyUsageOID.CLIENT_AUTH]), False)
            if server:
                builder = builder.add_extension(x509.SubjectAlternativeName([x509.DNSName('localhost')]), False)
            cert = builder.sign(signing_key, hashes.SHA256())
            (cls.root / (name + '.crt')).write_bytes(cert.public_bytes(serialization.Encoding.PEM))
            keypath = cls.root / (name + '.key')
            keypath.write_bytes(key.private_bytes(serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
            keypath.chmod(0o600)
            return cert, key

        ca = issue('ca')
        foreign = issue('foreign-ca')
        issue('server', ca, server=True)
        issue('expired-server', ca, server=True, expired=True)
        issue('bootstrap-peer', ca)
        issue('adopted', ca)
        issue('foreign-client', foreign)

    @classmethod
    def tearDownClass(cls):
        cls.temporary.cleanup()

    def context(self, role='adopted', ca='ca'):
        from reefy.mqtt_tls import client_context
        return client_context(str(self.root / (ca + '.crt')),
                              str(self.root / (role + '.crt')),
                              str(self.root / (role + '.key')))

    @contextmanager
    def peer(self, *, version=ssl.TLSVersion.TLSv1_3, certificate='server', mqtt_peer=False):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = context.maximum_version = version
        context.verify_mode = ssl.CERT_REQUIRED
        context.load_verify_locations(str(self.root / 'ca.crt'))
        context.load_cert_chain(str(self.root / (certificate + '.crt')),
                                str(self.root / (certificate + '.key')))
        listener = socket.socket()
        listener.bind(('127.0.0.1', 0))
        listener.listen(1)
        listener.settimeout(5)
        evidence = {}

        def exact(sock, count):
            data = b''
            while len(data) < count:
                chunk = sock.recv(count - len(data))
                if not chunk:
                    raise EOFError('MQTT peer closed')
                data += chunk
            return data

        def packet(sock):
            header = exact(sock, 1)[0]
            size, multiplier = 0, 1
            for _ in range(4):
                value = exact(sock, 1)[0]
                size += (value & 127) * multiplier
                if not value & 128:
                    return header, exact(sock, size)
                multiplier *= 128
            raise ValueError('invalid remaining length')

        def serve():
            try:
                raw, _ = listener.accept()
                with raw:
                    raw.settimeout(5)
                    with context.wrap_socket(raw, server_side=True) as sock:
                        evidence.update(protocol=sock.version(), certificate=bool(sock.getpeercert()))
                        if not mqtt_peer:
                            sock.sendall(b'authenticated')
                            return
                        header, body = packet(sock)
                        assert header == 0x10 and body[:6] == b'\x00\x04MQTT'
                        sock.sendall(b'\x20\x02\x00\x00')
                        header, body = packet(sock)
                        assert header == 0x82
                        topic_length = int.from_bytes(body[2:4], 'big')
                        topic = body[4:4 + topic_length]
                        sock.sendall(b'\x90\x03' + body[:2] + b'\x00')
                        header, body = packet(sock)
                        assert header == 0x30 and body[2:2 + len(topic)] == topic
                        evidence['payload'] = body[2 + len(topic):].decode()
                        assert len(body) < 128
                        sock.sendall(bytes([0x30, len(body)]) + body)
                        packet(sock)  # graceful MQTT DISCONNECT
            except (ssl.SSLError, ConnectionError, EOFError, OSError) as error:
                evidence['error'] = type(error).__name__
            except BaseException as error:
                evidence['unexpected'] = repr(error)

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        try:
            yield listener.getsockname()[1], evidence
        finally:
            thread.join(6)
            listener.close()
            self.assertFalse(thread.is_alive(), 'TLS peer did not terminate')
            self.assertNotIn('unexpected', evidence)

    def test_terminal_bootstrap_and_adopted_real_paho_roundtrip(self):
        # Generic certificate transport coverage. The reserved bootstrap.crt
        # image grant is intentionally not a directly usable MQTT identity.
        for role in ('bootstrap-peer', 'adopted'):
            with self.subTest(role=role), self.peer(mqtt_peer=True) as (port, evidence):
                identity = {'uuid': '11111111-1111-4111-8111-111111111111',
                    'bootstrap': False, 'config': {'MQTT_TRANSPORT': 'tcp'},
                    'ca': str(self.root / 'ca.crt'),
                    'certificate': str(self.root / (role + '.crt')),
                    'key': str(self.root / (role + '.key'))}
                client = self.bridge.configured_client(identity)
                arrived = threading.Event()
                messages = []
                client.on_connect = lambda c, u, f, r, p: c.subscribe('synthetic/tls', qos=0)
                client.on_subscribe = lambda c, u, mid, reasons, p: c.publish('synthetic/tls', role)
                def received(c, u, message):
                    messages.append(message.payload.decode())
                    arrived.set()
                client.on_message = received
                try:
                    client.connect('localhost', port)
                    client.loop_start()
                    self.assertTrue(arrived.wait(5), 'real MQTT roundtrip failed')
                    self.assertEqual(client.socket().version(), 'TLSv1.3')
                    self.assertEqual(messages, [role])
                finally:
                    client.disconnect()
                    client.loop_stop()
            self.assertEqual(evidence.get('protocol'), 'TLSv1.3')
            self.assertTrue(evidence['certificate'])
            self.assertEqual(evidence.get('payload'), role)

    def test_shared_image_credential_cannot_configure_a_mqtt_device(self):
        from unittest import mock
        from reefy import bootstrap_identity
        from reefy.mqtt_tls import configure_client
        client=mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        with mock.patch.object(bootstrap_identity,'BOOT_UUID',self.root/'absent-boot-uuid'):
            with self.assertRaisesRegex(ValueError,'enrollment is pending'):
                configure_client(client,str(self.root/'ca.crt'),str(self.root/'bootstrap.crt'),str(self.root/'bootstrap.key'))

    def test_refuses_tls12_server(self):
        with self.peer(version=ssl.TLSVersion.TLSv1_2) as (port, evidence):
            with socket.create_connection(('localhost', port), timeout=3) as raw:
                with self.assertRaises(ssl.SSLError):
                    self.context().wrap_socket(raw, server_hostname='localhost')
        self.assertNotIn('protocol', evidence)

    def test_refuses_wrong_hostname_untrusted_and_expired_server(self):
        for hostname, ca, certificate in [('wrong.invalid', 'ca', 'server'),
                ('localhost', 'foreign-ca', 'server'), ('localhost', 'ca', 'expired-server')]:
            with self.subTest(hostname=hostname, ca=ca, certificate=certificate):
                with self.peer(certificate=certificate) as (port, evidence):
                    with socket.create_connection(('localhost', port), timeout=3) as raw:
                        with self.assertRaises(ssl.SSLCertVerificationError):
                            self.context(ca=ca).wrap_socket(raw, server_hostname=hostname)
                self.assertNotIn('protocol', evidence)

    def test_server_refuses_missing_and_untrusted_client_certificate(self):
        for role in (None, 'foreign-client'):
            with self.subTest(role=role), self.peer() as (port, evidence):
                context = self.context(role) if role else ssl.create_default_context(cafile=str(self.root / 'ca.crt'))
                context.minimum_version = ssl.TLSVersion.TLSv1_3
                with socket.create_connection(('localhost', port), timeout=3) as raw:
                    with self.assertRaises(ssl.SSLError):
                        with context.wrap_socket(raw, server_hostname='localhost') as sock:
                            sock.recv(100)  # TLS 1.3 can deliver auth refusal after wrap_socket.
            self.assertNotIn('protocol', evidence)

    def test_all_device_clients_use_shared_policy(self):
        paths = [ROOT / 'usr/lib/reefy/reefy/control.py'] + [ROOT / 'usr/bin' / name for name in (
            'reefy-terminal-bridge', 'reefy-mqtt-pub', 'reefy-log-publisher', 'reefy-metrics-publisher')]
        for path in paths:
            with self.subTest(client=path.name):
                calls = [node for node in ast.walk(ast.parse(path.read_text())) if isinstance(node, ast.Call)]
                self.assertFalse(any(isinstance(c.func, ast.Attribute) and c.func.attr == 'tls_set' for c in calls))
                configurations = [c for c in calls if isinstance(c.func, ast.Name) and c.func.id == 'configure_client']
                self.assertEqual(len(configurations), 2 if path.name == 'control.py' else 1)
                self.assertFalse(any(isinstance(c.func, ast.Attribute) and c.func.attr == 'tls_set_context' for c in calls))


if __name__ == '__main__':
    if not REAL_DEPS:
        raise SystemExit('Install paho-mqtt==2.1.0 and cryptography for this explicit TLS gate')
    unittest.main()
