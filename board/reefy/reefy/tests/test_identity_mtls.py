"""Atomic direct-identity recovery and pre-write firmware downgrade fencing."""
import json
from pathlib import Path
import struct
import tempfile
import unittest
from unittest import mock
import _bootstrap
from reefy import identity_migration, identity_mtls

GENERATION = '11111111-1111-4111-8111-111111111111'


def image_entries(entries):
    archive = b''
    for name, data in [*entries, ('TRAILER!!!', b'')]:
        name = name.encode()+b'\0'
        fields = [1, 0o100644, 0, 0, 1, 0, len(data), 0, 0, 0, 0, len(name), 0]
        archive += b'070701'+b''.join(f'{field:08x}'.encode() for field in fields)+name
        archive += b'\0'*(-len(archive)%4)+data
        archive += b'\0'*(-len(archive)%4)
    pe = bytearray(512)
    pe[:2] = b'MZ'
    struct.pack_into('<I', pe, 0x3c, 64)
    pe[64:68] = b'PE\0\0'
    struct.pack_into('<HH', pe, 68, 0x8664, 1)
    pe[88:96] = b'.initrd\0'
    struct.pack_into('<IIII', pe, 96, len(archive), 0, len(archive), 512)
    return bytes(pe)+archive


def image(marker):
    return image_entries([('etc/reefy-mtls-policy', marker)])


class DirectIdentityTests(unittest.TestCase):
    def test_pending_activation_selects_candidate_after_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            root = state/'identity'
            bundle = root/GENERATION
            bundle.mkdir(parents=True)
            (root/'mtls-activation-intent').write_text(GENERATION)
            metadata = dict(profile=identity_mtls.PROFILE, generation=GENERATION)
            (bundle/'metadata.json').write_text(json.dumps(metadata))
            cert, key, selected = identity_migration.active_bundle(state/'device.crt', state/'device.key')
            self.assertEqual((cert,key), (bundle/'device.crt',bundle/'device.key'))
            self.assertTrue(selected['needs_activation'])
            self.assertFalse((root/'active').exists())

    def test_downgrade_guard_requires_supported_image_without_writing_it(self):
        with tempfile.TemporaryDirectory() as directory:
            candidate = Path(directory)/'candidate.efi'
            current = (None, None, dict(profile=identity_mtls.PROFILE))
            with mock.patch.object(identity_mtls, 'active_bundle', return_value=current):
                candidate.write_bytes(image((identity_mtls.PROFILE+'\n').encode()))
                before = candidate.read_bytes()
                identity_mtls.ensure_update_compatible(candidate)
                self.assertEqual(candidate.read_bytes(), before)
                candidate.write_bytes(image(b'unsupported-profile\n'))
                with self.assertRaises(ValueError):
                    identity_mtls.ensure_update_compatible(candidate)
                candidate.write_bytes(b'truncated')
                with self.assertRaises(ValueError):
                    identity_mtls.ensure_update_compatible(candidate)

    def test_endpoint_cannot_change_transport_or_deployment_shape(self):
        endpoint = dict(host='mqtt-pq.synthetic.invalid',port=443,transport='websockets',path='/mqtt')
        self.assertEqual(identity_mtls.validate_metadata(dict(broker=endpoint)), endpoint)
        for change in (dict(host='mqtt.synthetic.invalid'),dict(port=True),dict(path='/other'),dict(transport='tcp')):
            with self.assertRaises(ValueError):
                identity_mtls.validate_metadata(dict(broker=dict(endpoint,**change)))


class CanonicalImagePolicyTests(unittest.TestCase):
    def test_canonical_manifest_and_generated_guards_agree(self):
        from reefy.compatibility import boot_policy_files
        manifest = {'manifest_version': 1, 'protocols': {'crypto': {
            'profiles': ['mldsa65-mtls-v1', 'mldsa65-bootstrap-v1'], 'future': True}}}
        entries = [('usr/share/reefy/compatibility.json', json.dumps(manifest).encode()),
                   *boot_policy_files(manifest).items()]
        with tempfile.TemporaryDirectory() as tmp:
            candidate = Path(tmp)/'candidate.efi'
            candidate.write_bytes(image_entries(entries))
            self.assertTrue(identity_mtls._image_policy(candidate))
            self.assertTrue(identity_mtls._image_policy(candidate, marker='etc/reefy-bootstrap-policy', profile='mldsa65-bootstrap-v1'))
            candidate.write_bytes(image_entries(entries[:-1]))
            with self.assertRaisesRegex(ValueError, 'disagree'):
                identity_mtls._image_policy(candidate)
            candidate.write_bytes(image_entries(entries+[entries[0]]))
            with self.assertRaisesRegex(ValueError, 'Duplicate'):
                identity_mtls._image_policy(candidate)

    def test_invalid_canonical_never_falls_back_to_a_valid_legacy_marker(self):
        with tempfile.TemporaryDirectory() as tmp:
            candidate = Path(tmp)/'candidate.efi'
            for value in (b'null', b'{}', b'not-json',
                          b'{"manifest_version":1,"protocols":{"crypto":null}}'):
                candidate.write_bytes(image_entries([('usr/share/reefy/compatibility.json', value),
                    ('etc/reefy-mtls-policy', b'mldsa65-mtls-v1\n')]))
                with self.subTest(value=value), self.assertRaises(ValueError):
                    identity_mtls._image_policy(candidate)


if __name__ == '__main__':
    unittest.main()
