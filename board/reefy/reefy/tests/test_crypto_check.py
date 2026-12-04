"""Crypto diagnostics distinguish observed security from missing evidence."""
import contextlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import ssl
import subprocess
import tempfile
import unittest
from unittest import mock
import _bootstrap
from reefy import crypto_check as check


def facts(**changes):
    values = dict(protocol='TLSv1.3', group='X25519MLKEM768', cipher='TLS_AES_256_GCM_SHA384',
                  server_certificate=dict(public_key='ML-DSA-65', signature='ML-DSA-65'))
    values.update(changes)
    return values


def refusal():
    error = ssl.SSLError('Synthetic TLS peer refusal')
    error.reason = 'SSLV3_ALERT_HANDSHAKE_FAILURE'
    return error


class CryptoReportTests(unittest.TestCase):
    def test_tls13_does_not_imply_hybrid_or_strong_cipher(self):
        self.assertTrue(check.strong_transport(facts()))
        for changes in (dict(protocol='TLSv1.2'), dict(group='X25519'),
                        dict(cipher='TLS_AES_128_GCM_SHA256')):
            self.assertFalse(check.strong_transport(facts(**changes)))

    def test_mqtt_requires_real_admission_and_both_downgrade_refusals(self):
        metadata = dict(profile=check.DIRECT_PROFILE)
        with mock.patch.object(check, 'credentials', return_value=(None, None, metadata, 'device')), \
             mock.patch.object(check, 'mqtt_connection', side_effect=[facts(), refusal(), refusal()]) as connect:
            report = check.inspect_mqtt({})
        self.assertEqual(report['status'], 'PASS')
        self.assertEqual(connect.call_count, 3)
        self.assertTrue(report['facts']['missing_certificate_refused'])
        self.assertTrue(report['facts']['classical_group_refused'])

    def test_accepting_missing_certificate_fails(self):
        with mock.patch.object(check, 'credentials', return_value=(None, None, dict(profile=check.DIRECT_PROFILE), 'device')), \
             mock.patch.object(check, 'mqtt_connection', return_value=facts()):
            self.assertEqual(check.inspect_mqtt({})['status'], 'FAIL')

    def test_network_outage_or_bad_trust_is_not_a_successful_negative_test(self):
        for error in (OSError('synthetic unavailable host'), ssl.SSLCertVerificationError('synthetic untrusted CA'),
                      check.CheckFailed('Synthetic MQTT denial after TLS completed')):
            with mock.patch.object(check, 'credentials', return_value=(None, None, dict(profile=check.DIRECT_PROFILE), 'device')), \
                 mock.patch.object(check, 'mqtt_connection', side_effect=[facts(), error]):
                with self.assertRaises(type(error)):
                    check.inspect_mqtt({})

    def test_an_unexpected_tls_error_does_not_prove_policy_enforcement(self):
        with mock.patch.object(check, 'credentials', return_value=(None, None, dict(profile=check.DIRECT_PROFILE), 'device')), \
             mock.patch.object(check, 'mqtt_connection', side_effect=[facts(), ssl.SSLError('Synthetic internal failure')]):
            with self.assertRaises(check.Unavailable):
                check.inspect_mqtt({})

    def test_native_emqx_certificate_and_insufficient_security_alerts_are_refusals(self):
        missing, classical = refusal(), refusal()
        missing.reason = 'TLSV13_ALERT_CERTIFICATE_REQUIRED'
        classical.reason = 'TLSV1_ALERT_INSUFFICIENT_SECURITY'
        with mock.patch.object(check, 'credentials', return_value=(None, None, dict(profile=check.DIRECT_PROFILE), 'device')), \
             mock.patch.object(check, 'mqtt_connection', side_effect=[facts(), missing, classical]):
            self.assertEqual(check.inspect_mqtt({})['status'], 'PASS')

    def test_server_rsa_certificate_is_not_direct_pq_authentication(self):
        observed = facts(server_certificate=dict(public_key='rsaEncryption', signature='sha256WithRSAEncryption'))
        with mock.patch.object(check, 'credentials', return_value=(None, None, dict(profile=check.DIRECT_PROFILE), 'device')), \
             mock.patch.object(check, 'mqtt_connection', return_value=observed):
            self.assertEqual(check.inspect_mqtt({})['status'], 'FAIL')

    def test_https_reports_only_edge_and_classical_authentication(self):
        response = mock.Mock(status=200)
        connection = mock.Mock()
        connection.getresponse.return_value = response
        observed = facts(server_certificate=dict(public_key='rsaEncryption', signature='sha256WithRSAEncryption'))
        with mock.patch.object(check.http.client, 'HTTPSConnection', return_value=connection), \
             mock.patch.object(check.tls_policy, 'require_hybrid', side_effect=lambda context: context), \
             mock.patch.object(check, 'tls_facts', return_value=observed):
            report = check.inspect_https(dict(MQTT_BROKER='mqtt.synthetic.invalid'))
        self.assertEqual(report['status'], 'PASS')
        self.assertIn('classical certificate authentication', report['message'])
        self.assertEqual(report['facts']['origin_connection'], 'not_tested')
        self.assertEqual(report['facts']['public_certificate_chain_pq'], 'not_tested')
        connection.close.assert_called_once()

    def test_zero_tailscale_counters_are_incomplete_not_failure(self):
        with mock.patch.object(check, 'command', side_effect=[b'1.106.3\n', b'{"BackendState":"Running"}']), \
             mock.patch.object(check, 'tailscale_metrics', return_value=dict(hybrid=0, classical=0)):
            report = check.inspect_tailscale()
        self.assertEqual(report['status'], 'INCOMPLETE')
        self.assertIn('Idle peers', report['message'])

    def test_tailscale_history_is_explicitly_not_a_fresh_peer_probe(self):
        with mock.patch.object(check, 'command', side_effect=[b'1.106.3\n', b'{"BackendState":"Running"}']), \
             mock.patch.object(check, 'tailscale_metrics', return_value=dict(hybrid=1, classical=0)):
            report = check.inspect_tailscale()
        self.assertEqual(report['status'], 'PASS')
        self.assertEqual(report['facts']['counter_scope'], 'daemon_lifetime_all_peers')
        self.assertIn('historical', report['message'])

    def peer_probe(self, *, fresh=True, hybrid=1, classical=0):
        before = dict(HostName='synthetic-peer', LastHandshake='', RxBytes=0, TxBytes=0)
        after = dict(before, LastHandshake='synthetic-fresh' if fresh else '', RxBytes=100, TxBytes=100)
        states = [dict(BackendState='Running', Peer=dict(synthetic=peer)) for peer in (before, after)]
        with mock.patch.object(check, 'command', side_effect=[b'1.106.3\n', json.dumps(states[0]).encode(), json.dumps(states[0]).encode(), b'pong', json.dumps(states[1]).encode()]) as command, \
             mock.patch.object(check, 'tailscale_metrics', side_effect=[dict(hybrid=0, classical=0), dict(hybrid=hybrid, classical=classical)]):
            report = check.inspect_tailscale('synthetic-peer')
        self.assertIn('--tsmp', command.call_args_list[3].args[0])
        return report

    def test_peer_probe_binds_fresh_handshake_and_encrypted_traffic(self):
        self.assertEqual(self.peer_probe()['status'], 'PASS')

    def test_existing_peer_session_does_not_prove_a_fresh_hybrid_handshake(self):
        self.assertEqual(self.peer_probe(fresh=False, hybrid=0)['status'], 'INCOMPLETE')

    def test_classical_peer_handshake_fails_and_counter_reset_is_incomplete(self):
        self.assertEqual(self.peer_probe(classical=1)['status'], 'FAIL')
        self.assertEqual(self.peer_probe(hybrid=-1)['status'], 'INCOMPLETE')

    def test_local_only_never_runs_network_probes(self):
        passed = lambda name: check.row(name, 'PASS', 'Synthetic check passed')
        with mock.patch.object(check, 'load_config', return_value={}), \
             mock.patch.object(check, 'inspect_runtime', return_value=passed('runtime')), \
             mock.patch.object(check, 'inspect_identity', return_value=passed('mqtt_certificate')), \
             mock.patch.object(check, 'inspect_tailscale', return_value=passed('tailscale')), \
             mock.patch.object(check, 'inspect_mqtt') as mqtt, mock.patch.object(check, 'inspect_https') as https:
            report = check.collect(local_only=True)
        mqtt.assert_not_called()
        https.assert_not_called()
        self.assertEqual(report['status'], 'INCOMPLETE')
        self.assertEqual([r['status'] for r in report['checks'][2:4]], ['NOT_TESTED']*2)

    def test_raw_exceptions_and_config_secrets_do_not_escape(self):
        secret = 'synthetic-secret-do-not-display'
        with mock.patch.object(check, 'load_config', return_value=dict(MQTT_BROKER=secret)), \
             mock.patch.object(check, 'inspect_runtime', side_effect=RuntimeError(secret)), \
             mock.patch.object(check, 'inspect_identity', side_effect=PermissionError(secret)), \
             mock.patch.object(check, 'inspect_mqtt', side_effect=ssl.SSLError(secret)), \
             mock.patch.object(check, 'inspect_https', side_effect=OSError(secret)), \
             mock.patch.object(check, 'inspect_tailscale', side_effect=ValueError(secret)):
            report = check.collect()
        self.assertEqual(report['status'], 'FAIL')
        self.assertNotIn(secret, json.dumps(report)+check.render(report))
        self.assertIn('run with sudo', report['checks'][1]['message'])

    def test_exit_codes_json_version_and_readable_default(self):
        for status, code in (('PASS', 0), ('FAIL', 1), ('INCOMPLETE', 2)):
            report = dict(schema_version=1, status=status, checks=[], scope='Synthetic scope')
            with mock.patch.object(check, 'collect', return_value=report), contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(check.main(['--json']), code)
            self.assertEqual(json.loads(output.getvalue()), report)
            self.assertIn('Result: '+status, check.render(report))

    def test_peer_option_cannot_turn_into_flags_or_bypass_local_only(self):
        for arguments in (['--local-only', '--peer', 'synthetic-peer'], ['--peer=-other'], ['--peer', 'two peers']):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
                check.main(arguments)
            self.assertEqual(raised.exception.code, 2)

    def test_compact_rows_preserve_key_crypto_details_and_fit_one_screen(self):
        report = dict(status='PASS', scope='Synthetic limited scope', checks=[
            check.row('runtime', 'PASS', 'Synthetic runtime', openssl='OpenSSL 3.6.5', firmware_version='v-synthetic'),
            check.row('mqtt_certificate', 'PASS', 'Synthetic certificate', public_key='ML-DSA-65', expires='2030-01-01'),
            check.row('mqtt_connection', 'PASS', 'Synthetic MQTT', **facts(), missing_certificate_refused=True,
                      classical_group_refused=True, certificate_and_hostname_verified=True),
            check.row('reefy_https', 'PASS', 'Synthetic HTTPS', **facts(
                server_certificate=dict(public_key='rsaEncryption', signature='sha256WithRSAEncryption')),
                http_status=200, certificate_and_hostname_verified=True),
            check.row('tailscale', 'PASS', 'Synthetic history', version='1.106.3', daemon_state='Running',
                      completed_handshakes=dict(hybrid=1, classical=0), peer_probe_requested=False)])
        for width in (44, 60, 80, 100):
            output = check.render(report, width=width)
            self.assertTrue(all(len(line) <= width for line in output.splitlines()))
            self.assertLessEqual(len(output.splitlines()), 22, 'Leave room for the command and prompt on an 80x24 terminal')
            for value in ('ML-DSA-65', 'X25519MLKEM768', 'AES-256-GCM', 'RSA auth', '2030-01-01', '(recorded)'):
                self.assertIn(value, re.sub(r'\s+', ' ', output))
        output = check.render(report)
        self.assertIn('missing cert/classical KEX rejected', output)
        self.assertIn('CA/hostname verified', output)
        for unwanted in ('Counter scope', 'Evidence', 'Peer probe', 'CDN to origin', 'Not requested'):
            self.assertNotIn(unwanted, output)
        self.assertNotIn('--json', output)

    def test_five_failures_still_show_every_status_and_fit_one_screen(self):
        names = ('runtime', 'mqtt_certificate', 'mqtt_connection', 'reefy_https', 'tailscale')
        report = dict(status='FAIL', checks=[check.row(name, 'FAIL', 'Synthetic failure with a useful reason. '*4) for name in names])
        for width in (44, 80):
            output = check.render(report, width=width)
            self.assertEqual(output.count('[FAIL]'), 5)
            self.assertLessEqual(len(output.splitlines()), 22)
            self.assertIn('...', output)

    def test_colour_requires_a_capable_tty_and_respects_no_color(self):
        stream = mock.Mock()
        stream.isatty.return_value = True
        with mock.patch.dict(os.environ, {'TERM': 'xterm-256color'}, clear=True):
            self.assertTrue(check.colour_supported(stream))
            with mock.patch.dict(os.environ, {'NO_COLOR': ''}):
                self.assertFalse(check.colour_supported(stream))
            with mock.patch.dict(os.environ, {'TERM': 'dumb'}):
                self.assertFalse(check.colour_supported(stream))
            stream.isatty.return_value = False
            self.assertFalse(check.colour_supported(stream))

    def test_coloured_report_retains_identical_plain_text(self):
        report = dict(status='INCOMPLETE', checks=[check.row('mqtt_certificate', 'INCOMPLETE', 'Synthetic pending')], scope='Synthetic scope')
        coloured = check.render(report, colour=True)
        self.assertIn('\033[33m', coloured)
        self.assertEqual(re.sub(r'\x1b\[[0-9;]*m', '', coloured), check.render(report))

    def test_json_has_no_colour_even_on_a_colour_capable_tty(self):
        report = dict(schema_version=1, status='PASS', checks=[], scope='Synthetic scope')
        with mock.patch.object(check, 'collect', return_value=report), \
             mock.patch.object(check, 'colour_supported', return_value=True), \
             contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(check.main(['--json']), 0)
        self.assertNotIn('\033', output.getvalue())
        self.assertEqual(json.loads(output.getvalue()), report)


@unittest.skipUnless(shutil.which('openssl'), 'OpenSSL required for actual certificate checks')
class RealCertificateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temporary.cleanup)
        cls.bundle = Path(cls.temporary.name)
        cls.cert, cls.key = cls.bundle/'device.crt', cls.bundle/'device.key'
        result = subprocess.run(['openssl', 'req', '-x509', '-newkey', 'ML-DSA-65', '-nodes',
                                 '-subj', '/CN=synthetic-crypto-check', '-days', '1',
                                 '-keyout', str(cls.key), '-out', str(cls.cert)], capture_output=True)
        if result.returncode:
            raise unittest.SkipTest('Host OpenSSL lacks ML-DSA-65; native firmware E2E covers this runtime')
        for name in ('issuer.crt', 'server-trust.crt'):
            (cls.bundle/name).write_bytes(cls.cert.read_bytes())
        cls.metadata = dict(profile=check.DIRECT_PROFILE, bundle=str(cls.bundle), needs_activation=False)

    def test_real_mldsa_certificate_key_and_installed_chain(self):
        before = {p.name: p.read_bytes() for p in self.bundle.iterdir()}
        with mock.patch.object(check, 'credentials', return_value=(self.cert, self.key, self.metadata, 'device')):
            report = check.inspect_identity({})
        self.assertEqual(report['status'], 'PASS')
        self.assertEqual(report['facts']['public_key'], 'ML-DSA-65')
        self.assertEqual(report['facts']['signature'], 'ML-DSA-65')
        self.assertTrue(report['facts']['key_matches'])
        self.assertTrue(report['facts']['installed_chain_verified'])
        self.assertEqual({p.name: p.read_bytes() for p in self.bundle.iterdir()}, before)

    def test_mismatched_real_private_key_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            other = Path(directory)/'other.key'
            subprocess.run(['openssl', 'genpkey', '-algorithm', 'ML-DSA-65', '-out', str(other)], check=True, capture_output=True)
            with mock.patch.object(check, 'credentials', return_value=(self.cert, other, self.metadata, 'device')):
                report = check.inspect_identity({})
        self.assertEqual(report['status'], 'FAIL')
        self.assertFalse(report['facts']['key_matches'])

    def test_expired_certificate_is_not_accepted(self):
        from datetime import datetime, timezone, timedelta
        future = datetime.now(timezone.utc)+timedelta(days=3)
        with mock.patch.object(check, 'datetime', wraps=check.datetime) as clock, \
             mock.patch.object(check, 'credentials', return_value=(self.cert, self.key, self.metadata, 'device')):
            clock.now.return_value = future
            self.assertEqual(check.inspect_identity({})['status'], 'FAIL')

    def test_pending_identity_is_not_reported_as_active(self):
        with mock.patch.object(check, 'credentials', return_value=(self.cert, self.key, dict(self.metadata, needs_activation=True), 'device')):
            self.assertEqual(check.inspect_identity({})['status'], 'INCOMPLETE')


if __name__ == '__main__':
    unittest.main()
