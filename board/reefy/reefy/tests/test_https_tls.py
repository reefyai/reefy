"""Managed URL policy and refusal of unsupported TLS runtimes."""
import ssl
import unittest
from pathlib import Path
import tempfile
from unittest import mock
import _bootstrap
from reefy import https_tls, tls_policy


class HTTPSPolicyTests(unittest.TestCase):
    def test_managed_hosts_are_exact_or_subdomains(self):
        for url in ('https://reefy.dev/api', 'https://cdn.reefy.dev/image',
                    'https://REEFY.DEV./api', 'https://%72eefy.dev/api'):
            self.assertTrue(https_tls.managed_url(url))
            self.assertIn('X25519MLKEM768', https_tls.curl_policy(url))
        for url in ('https://reefy.dev.foreign.invalid/x', 'https://notreefy.dev/x',
                    'https://ghcr.io/v2/'):
            self.assertFalse(https_tls.managed_url(url))
            self.assertEqual(https_tls.curl_policy(url), [])

    def test_curl_and_python_use_the_same_policy_owner(self):
        with mock.patch.object(tls_policy, 'HYBRID_GROUP', 'synthetic-hybrid'), \
                mock.patch.object(tls_policy, 'CIPHERSUITES', 'synthetic-cipher'):
            context = mock.Mock()
            tls_policy.require_hybrid(context)
            # The curl adapter must read the canonical module values too.
            policy = https_tls.curl_policy('https://api.synthetic.invalid/x', domain='synthetic.invalid')
            self.assertEqual(policy[policy.index('--curves')+1], context._set_groups.call_args.args[0])
            self.assertEqual(policy[policy.index('--tls13-ciphers')+1], context._set_ciphersuites.call_args.args[0])

    def test_custom_deployment_and_downgrade_refusal(self):
        url = 'https://cdn.synthetic.invalid/image'
        self.assertIn('X25519MLKEM768', https_tls.curl_policy(url, domain='synthetic.invalid'))
        for url in ('http://reefy.dev/image', 'https://user@reefy.dev/image',
                    'https://reefy.dev/\\foreign.invalid'):
            with self.assertRaises(https_tls.HTTPSPolicyError):
                https_tls.curl_policy(url)
        self.assertEqual(https_tls.deployment_domain('mqtt-pq.synthetic.invalid'), 'synthetic.invalid')

    def test_failed_download_preserves_existing_file_and_cleans_partial(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'artifact'
            path.write_bytes(b'synthetic-existing-data')
            response = mock.MagicMock()
            response.__enter__.return_value.read.side_effect = [b'partial', OSError('synthetic connection loss')]
            with mock.patch.object(https_tls, 'open_url', return_value=response):
                with self.assertRaises(OSError):
                    https_tls.download_file('https://reefy.dev/artifact', path)
            self.assertEqual(path.read_bytes(), b'synthetic-existing-data')
            self.assertEqual(list(Path(directory).iterdir()), [path])

    def test_unsupported_runtime_is_refused_before_transport(self):
        with self.assertRaises(RuntimeError):
            tls_policy.require_hybrid(object())
        ctx = mock.Mock()
        self.assertIs(tls_policy.require_hybrid(ctx, mldsa=True), ctx)
        self.assertEqual(ctx.minimum_version, ssl.TLSVersion.TLSv1_3)
        self.assertEqual(ctx.maximum_version, ssl.TLSVersion.TLSv1_3)
        ctx._set_groups.assert_called_once_with('X25519MLKEM768')
        ctx._set_signature_algorithms.assert_called_once_with('mldsa65')


if __name__ == '__main__':
    unittest.main()
