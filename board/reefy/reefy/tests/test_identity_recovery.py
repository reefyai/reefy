"""Native OpenSSL response signatures and durable recovery state checks."""
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

import _bootstrap
from reefy import identity_recovery as recovery, identity_mtls


@unittest.skipUnless(shutil.which('openssl'), 'OpenSSL required')
class ResponseSignatureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temporary.cleanup)
        cls.root = Path(cls.temporary.name)
        def run(*args):
            return subprocess.run(['openssl', *args], capture_output=True)
        result = run('req', '-x509', '-newkey', 'ML-DSA-65', '-nodes', '-subj', '/CN=Synthetic root',
                     '-days', '1', '-keyout', str(cls.root/'root.key'), '-out', str(cls.root/'root.crt'))
        if result.returncode:
            raise unittest.SkipTest('Host OpenSSL lacks ML-DSA; native firmware E2E covers the target runtime')
        assert run('req', '-new', '-newkey', 'ML-DSA-65', '-nodes', '-subj', '/CN=synthetic.invalid',
                   '-keyout', str(cls.root/'server.key'), '-out', str(cls.root/'server.csr')).returncode == 0
        (cls.root/'extensions').write_text('basicConstraints=critical,CA:FALSE\nextendedKeyUsage=serverAuth\nsubjectAltName=DNS:synthetic.invalid\n')
        assert run('x509', '-req', '-in', str(cls.root/'server.csr'), '-CA', str(cls.root/'root.crt'),
                   '-CAkey', str(cls.root/'root.key'), '-set_serial', '2', '-days', '1',
                   '-extfile', str(cls.root/'extensions'), '-out', str(cls.root/'server.crt')).returncode == 0

    def envelope(self):
        request, result = dict(profile=recovery.PROFILE), dict(activated=True, generation='synthetic')
        message = recovery.RESPONSE_DOMAIN+recovery.canonical(dict(aud='identity.recovery.activate',
            request_sha256=recovery.hashlib.sha256(recovery.canonical(request)).hexdigest(), result=result))
        signature = recovery.command(['pkeyutl', '-sign', '-rawin', '-inkey', str(self.root/'server.key')], data=message)
        return request, dict(result=result, server_certificate_pem=(self.root/'server.crt').read_text(),
                             signature=recovery.b64(signature))

    def test_real_mldsa_signature_and_pinned_root_verify(self):
        request, envelope = self.envelope()
        result = recovery.verify_response('activate', request, envelope, self.root/'root.crt', 'synthetic.invalid')
        self.assertEqual(result, envelope['result'])

    def test_modified_acknowledgment_or_request_or_hostname_is_rejected(self):
        for mutation in ('result', 'request', 'hostname', 'audience'):
            request, envelope = self.envelope()
            domain, operation = 'synthetic.invalid', 'activate'
            if mutation == 'result':
                envelope['result']['activated'] = False
            elif mutation == 'request':
                request['profile'] = 'foreign'
            elif mutation == 'hostname':
                domain = 'foreign.invalid'
            else:
                operation = 'prepare'
            with self.subTest(mutation=mutation), self.assertRaises(subprocess.CalledProcessError):
                recovery.verify_response(operation, request, envelope, self.root/'root.crt', domain)

    def test_stale_committed_candidate_does_not_block_next_renewal(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            root = state/'identity'
            generation = '11111111-1111-4111-8111-111111111111'
            bundle = root/generation
            bundle.mkdir(parents=True)
            (root/'active').write_text(generation)
            (root/'mtls-candidate').write_text(generation)
            (bundle/'device.key').write_bytes((self.root/'server.key').read_bytes())
            (bundle/'request.json').write_text(json.dumps(dict(csr='synthetic-stale-request')))
            metadata = dict(profile=identity_mtls.PROFILE, generation=generation, needs_activation=False)
            control = SimpleNamespace(client_cert=str(state/'device.crt'), client_key=str(state/'device.key'),
                device_uuid='00000000-0000-4000-8000-000000000001', config={'MQTT_USER_ID':'synthetic-owner'})
            with mock.patch.object(identity_mtls, 'active_bundle', return_value=(bundle/'device.crt', bundle/'device.key', metadata)):
                replacement, request = identity_mtls._prepare_bundle(root, control)
            self.assertNotEqual(replacement, bundle, 'A stale committed marker must not reuse a superseded predecessor')
            self.assertNotEqual(identity_mtls._key_digest(replacement/'device.key'), identity_mtls._key_digest(bundle/'device.key'))
            self.assertEqual(request['predecessor_generation'], generation)
            self.assertEqual((root/'active').read_text(), generation)


class RecoveryPersistenceTests(unittest.TestCase):
    def test_lost_activation_reply_retries_same_intent_without_new_key(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            root = state/'identity'
            generation = '11111111-1111-4111-8111-111111111111'
            bundle = root/generation
            bundle.mkdir(parents=True)
            (root/'mtls-activation-intent').write_text(generation)
            (root/'mtls-candidate').write_text(generation)
            metadata = dict(profile=identity_mtls.PROFILE, generation=generation,
                            bundle=str(bundle), needs_activation=True)
            control = SimpleNamespace(client_cert=str(state/'device.crt'), client_key=str(state/'device.key'))
            with mock.patch.object(recovery, 'active_bundle', return_value=(bundle/'device.crt', bundle/'device.key', metadata)), \
                 mock.patch.object(recovery, '_activate', side_effect=recovery.RecoveryError(503)), \
                 mock.patch.object(identity_mtls, '_prepare_bundle') as prepare:
                with self.assertRaises(recovery.RecoveryError):
                    recovery.renew(control)
                self.assertEqual((root/'mtls-activation-intent').read_text(), generation)
                self.assertFalse((root/'active').exists())
                prepare.assert_not_called()
            with mock.patch.object(recovery, 'active_bundle', return_value=(bundle/'device.crt', bundle/'device.key', metadata)), \
                 mock.patch.object(recovery, '_activate'), mock.patch.object(identity_mtls, '_prepare_bundle') as prepare:
                self.assertTrue(recovery.renew(control))
                prepare.assert_not_called()
            self.assertEqual((root/'active').read_text(), generation)
            self.assertFalse((root/'mtls-activation-intent').exists())
            self.assertFalse((root/'mtls-candidate').exists())

    def test_crash_after_intent_cleanup_does_not_orphan_a_candidate(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            generation = '11111111-1111-4111-8111-111111111111'
            intent, pending = root/'mtls-activation-intent', root/'mtls-candidate'
            intent.write_text(generation)
            pending.write_text(generation)
            original = Path.unlink
            def power_loss(path, *args, **kwargs):
                result = original(path, *args, **kwargs)
                if path == intent:
                    raise OSError('Synthetic interruption after intent removal')
                return result
            with mock.patch.object(Path, 'unlink', power_loss), self.assertRaises(OSError):
                recovery._finish(root, generation)
            self.assertEqual((root/'active').read_text(), generation)
            self.assertFalse(pending.exists(), 'A durable active pointer must not leave a blocking pending marker')

    def test_recovery_disallows_redirects_and_keeps_http_errors_non_authorizing(self):
        control = SimpleNamespace(config=dict(MQTT_BROKER='mqtt.synthetic.invalid'))
        error = recovery.urllib.error.HTTPError('https://synthetic.invalid/api', 403, 'Synthetic refusal', {}, None)
        with mock.patch.object(recovery.https_tls, 'open_url', side_effect=error) as opened:
            with self.assertRaises(recovery.RecoveryError) as raised:
                recovery._post(control, 'challenge', {}, Path('synthetic-root.crt'))
        self.assertEqual(raised.exception.status, 403)
        self.assertFalse(opened.call_args.kwargs['allow_redirects'])


if __name__ == '__main__':
    unittest.main()
