"""Bootstrap key ownership, durable activation and offline retry boundaries."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest import mock

import _bootstrap
from reefy import bootstrap_identity as boot

BOOT='11111111-1111-4111-8111-111111111111'
GEN='22222222-2222-4222-8222-222222222222'


class BootstrapIdentityTests(unittest.TestCase):
    def test_adoption_key_and_exact_csr_survive_parallel_reconnects(self):
        with tempfile.TemporaryDirectory() as directory:
            key=Path(directory)/'device.key'
            with ThreadPoolExecutor(max_workers=4) as workers:
                values=list(workers.map(lambda _:boot.adoption_csr(key,'synthetic-bootstrap'),range(8)))
            self.assertEqual(len(set(values)),1)
            original=key.read_bytes()
            self.assertEqual(boot.adoption_csr(key,'synthetic-bootstrap'),values[0])
            self.assertEqual(key.read_bytes(),original)
            self.assertEqual(key.stat().st_mode&0o777,0o600)
            self.assertIn(b'ML-DSA-65',boot.command(['pkey','-in',str(key),'-text','-noout']))

    def test_new_boot_cannot_reuse_a_previous_immutable_adoption_pin(self):
        with tempfile.TemporaryDirectory() as directory:
            key=Path(directory)/'device.key'
            first=boot.adoption_csr(key,'synthetic-bootstrap',bootstrap_uuid=BOOT)
            self.assertEqual(first,boot.adoption_csr(key,'synthetic-bootstrap',bootstrap_uuid=BOOT))
            previous=key.read_bytes()
            second=boot.adoption_csr(key,'synthetic-bootstrap',bootstrap_uuid=GEN)
            self.assertNotEqual(previous,key.read_bytes())
            self.assertNotEqual(first,second)
            self.assertEqual(second,boot.adoption_csr(key,'synthetic-bootstrap',bootstrap_uuid=GEN))
            identity=key.parent/'identity'
            identity.mkdir()
            (identity/'bootstrap-adoption-intent').write_text(GEN)
            with self.assertRaisesRegex(ValueError,'cannot be replaced'):
                boot.adoption_csr(key,'synthetic-bootstrap',bootstrap_uuid=BOOT)
            self.assertEqual(second,boot.adoption_csr(key,'synthetic-bootstrap',bootstrap_uuid=GEN))

    def test_shared_image_key_is_never_selected_before_enrollment(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(boot,'BOOT_UUID',Path(directory)/'boot-uuid'):
            with self.assertRaisesRegex(ValueError,'enrollment is pending'):
                boot.selected('/synthetic/bootstrap.crt','/synthetic/bootstrap.key')
            boot.BOOT_UUID.write_text(BOOT)
            with mock.patch.object(boot,'ROOT',Path(directory)/'identities'):
                with self.assertRaisesRegex(ValueError,'enrollment is pending'):
                    boot.selected('/synthetic/bootstrap.crt','/synthetic/bootstrap.key')
            self.assertIsNone(boot.selected('/synthetic/device.crt','/synthetic/device.key'))

    def test_offline_boot_retries_until_unique_identity_is_ready(self):
        plane=SimpleNamespace(client_cert='/synthetic/bootstrap.crt',client_key='/synthetic/bootstrap.key')
        ready=(Path('certificate'),Path('private'),{})
        with mock.patch.object(boot,'selected',side_effect=[ValueError(),ValueError(),ready]), \
             mock.patch.object(boot,'ensure',side_effect=[OSError('synthetic offline'),True]) as ensure, \
             mock.patch.object(boot,'command_checkend',return_value=True), \
             mock.patch.object(boot.time,'sleep') as sleep:
            boot.wait_ready(plane)
            self.assertEqual(ensure.call_count,2)
            self.assertEqual(sleep.call_count,1)
            self.assertGreater(sleep.call_args.args[0],0)

    def test_valid_bootstrap_remains_usable_during_renewal_outage(self):
        plane=SimpleNamespace(client_cert='bootstrap.crt',client_key='bootstrap.key')
        with mock.patch.object(boot,'selected',return_value=(Path('cert'),Path('key'),{})), \
             mock.patch.object(boot,'command_checkend',return_value=True), \
             mock.patch.object(boot,'ensure') as ensure:
            boot.wait_ready(plane)
            ensure.assert_not_called()

    def test_leaf_covering_grant_expiry_does_not_loop_on_reconnect(self):
        timestamp=1800000000
        with mock.patch.object(boot.time,'time',return_value=timestamp), \
             mock.patch.object(boot,'command_checkend',return_value=True) as check:
            self.assertTrue(boot._healthy(Path('certificate'),dict(grant_expires_at=timestamp+20*86400)))
            check.assert_called_once_with(Path('certificate'),20*86400-60)
        with mock.patch.object(boot,'command_checkend',return_value=False):
            self.assertFalse(boot._healthy(Path('certificate'),{}))

    def test_resume_adoption_publishes_only_authenticated_committed_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            state=Path(directory)
            root=state/'identity'
            bundle=root/GEN
            bundle.mkdir(parents=True)
            metadata=dict(generation=GEN,profile=boot.identity_mtls.PROFILE,device_uuid=BOOT,
                public_id='synthetic-owner',broker=dict(host='mqtt-pq.synthetic.invalid',port=443,transport='websockets',path='/mqtt'))
            (bundle/'metadata.json').write_text(json.dumps(metadata))
            (bundle/'device.crt').write_bytes(b'synthetic-committed-chain')
            (root/'bootstrap-adoption-intent').write_text(GEN)
            (state/'app-data').write_bytes(b'synthetic-preserved')
            config=dict(MQTT_USER_ID='synthetic-owner',MQTT_BROKER='mqtt.synthetic.invalid')
            def check_before_ack(*args,**kwargs):
                self.assertFalse((root/'active').exists())
                self.assertFalse((state/'device-uuid').exists())
            with mock.patch.object(boot,'_activate',side_effect=check_before_ack) as activate:
                self.assertTrue(boot.resume_adoption(config,state))
                activate.assert_called_once()
            self.assertEqual((root/'active').read_text(),GEN)
            self.assertEqual((state/'device-uuid').read_text(),BOOT)
            self.assertEqual((state/'device.crt').read_bytes(),b'synthetic-committed-chain')
            self.assertFalse((root/'bootstrap-adoption-intent').exists())
            self.assertEqual((state/'app-data').read_bytes(),b'synthetic-preserved')
            self.assertFalse(boot.resume_adoption(config,state))

    def test_resume_failure_retains_intent_and_does_not_activate(self):
        with tempfile.TemporaryDirectory() as directory:
            state=Path(directory)
            root=state/'identity'
            bundle=root/GEN
            bundle.mkdir(parents=True)
            metadata=dict(generation=GEN,profile=boot.identity_mtls.PROFILE,device_uuid=BOOT,
                public_id='synthetic-owner',broker=dict(host='mqtt-pq.synthetic.invalid'))
            (bundle/'metadata.json').write_text(json.dumps(metadata))
            (root/'bootstrap-adoption-intent').write_text(GEN)
            config=dict(MQTT_USER_ID='synthetic-owner',MQTT_BROKER='mqtt.synthetic.invalid')
            with mock.patch.object(boot,'_activate',side_effect=OSError('synthetic delivery failure')):
                with self.assertRaises(OSError):
                    boot.resume_adoption(config,state)
            self.assertEqual((root/'bootstrap-adoption-intent').read_text(),GEN)
            self.assertFalse((root/'active').exists())
            self.assertFalse((state/'device-uuid').exists())


if __name__=='__main__':
    unittest.main()
