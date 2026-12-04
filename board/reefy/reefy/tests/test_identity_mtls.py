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


def image(marker):
    name = b'etc/reefy-mtls-policy\0'
    data = marker
    fields = [1, 0o100644, 0, 0, 1, 0, len(data), 0, 0, 0, 0, len(name), 0]
    cpio = b'070701'+b''.join(f'{field:08x}'.encode() for field in fields)+name
    cpio += b'\0'*(-len(cpio)%4)+data
    pe = bytearray(512)
    pe[:2] = b'MZ'
    struct.pack_into('<I', pe, 0x3c, 64)
    pe[64:68] = b'PE\0\0'
    struct.pack_into('<H', pe, 70, 1)
    pe[88:96] = b'.initrd\0'
    struct.pack_into('<IIII', pe, 96, len(cpio), 0, len(cpio), 512)
    return bytes(pe)+cpio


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


if __name__ == '__main__':
    unittest.main()
