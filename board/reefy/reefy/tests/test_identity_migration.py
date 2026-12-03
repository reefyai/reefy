"""Real cross-library signatures and crash-safe credential selection."""
import base64
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

import _bootstrap
from reefy import identity_migration as migration

try:
    from cryptography import x509
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding, mldsa
    SUPPORTED = b'ML-DSA-65' in subprocess.check_output(['openssl','list','-signature-algorithms'])
except (ImportError,OSError,subprocess.CalledProcessError):
    SUPPORTED = False


@unittest.skipUnless(SUPPORTED, 'dedicated PQ crypto gate needs ML-DSA-capable OpenSSL and cryptography')
class IdentityMigrationTests(unittest.TestCase):
    def test_preparation_proves_all_three_private_keys_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as directory:
            state=Path(directory)
            key=migration.command(['genpkey','-algorithm','RSA','-pkeyopt','rsa_keygen_bits:2048'])
            migration.atomic(state/'device.key',key)
            sentinel=state/'app-data';sentinel.write_bytes(b'synthetic-preserved')
            device='11111111-1111-4111-8111-111111111111'
            with migration.migration_lock(state) as root:
                bundle,payload=migration.prepare_bundle(root,device,'synthetic-owner',state/'device.key')
                claims={k:v for k,v in payload.items() if k not in ('old_signature','rsa_signature','pq_signature')}
                message=migration.canonical(dict(claims,device_uuid=device,public_id='synthetic-owner'))
                decode=lambda value:base64.urlsafe_b64decode(value+'='*(-len(value)%4))
                original=serialization.load_pem_private_key(key,None).public_key()
                replacement=x509.load_pem_x509_csr(payload['csr'].encode()).public_key()
                pq=serialization.load_pem_public_key(payload['pq_public_pem'].encode())
                self.assertIsInstance(pq,mldsa.MLDSA65PublicKey)
                self.assertEqual(replacement.key_size,4096)
                original.verify(decode(payload['old_signature']),message,padding.PKCS1v15(),hashes.SHA256())
                replacement.verify(decode(payload['rsa_signature']),message,padding.PKCS1v15(),hashes.SHA256())
                pq.verify(decode(payload['pq_signature']),message)
                with self.assertRaises(InvalidSignature):
                    pq.verify(decode(payload['pq_signature']),message+b'altered')
                again,repeated=migration.prepare_bundle(root,device,'synthetic-owner',state/'device.key')
                self.assertEqual((again,repeated),(bundle,payload))
                for name in ('device.key','pq.key','request.json','metadata.json'):
                    self.assertEqual((bundle/name).stat().st_mode & 0o777,0o600)
                self.assertFalse((root/'active').exists())
            self.assertEqual((state/'device.key').read_bytes(),key)
            self.assertEqual(sentinel.read_bytes(),b'synthetic-preserved')

    def test_failed_atomic_switch_preserves_previous_generation(self):
        with tempfile.TemporaryDirectory() as directory:
            pointer=Path(directory)/'identity/active'
            migration.atomic(pointer,b'previous-complete-generation')
            with mock.patch.object(migration.os,'replace',side_effect=OSError('synthetic power loss')):
                with self.assertRaises(OSError):
                    migration.atomic(pointer,b'candidate-generation')
            self.assertEqual(pointer.read_bytes(),b'previous-complete-generation')
            self.assertEqual(list(pointer.parent.glob('.pending-*')),[])

    def test_active_pointer_cannot_escape_identity_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            state=Path(directory)
            migration.atomic(state/'identity/active',b'../../foreign-device')
            with self.assertRaises(ValueError):
                migration.active_bundle(state/'device.crt',state/'device.key')


if __name__=='__main__':
    if not SUPPORTED:
        raise SystemExit('Actual PQ crypto dependencies are required for this explicit gate')
    unittest.main()
