"""Native recipe/hash selection must never become another maintained pin."""
import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest import mock
from types import SimpleNamespace

SPEC = importlib.util.spec_from_file_location('pq_test_openssl', Path(__file__).with_name('pq-test-openssl.py'))
builder = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(builder)


class NativeOpenSSLSourceTests(unittest.TestCase):
    def test_selects_only_hash_for_the_native_archive(self):
        with tempfile.TemporaryDirectory() as tmp:
            package = Path(tmp)
            (package/'libopenssl.mk').write_text('LIBOPENSSL_VERSION = 8.9.10\n')
            (package/'libopenssl.hash').write_text('sha256  '+'a'*64+'  openssl-8.9.10.tar.gz\nsha256  '+'b'*64+'  LICENSE.txt\n')
            value = builder.native_source(package)
            self.assertEqual(value['version'], '8.9.10')
            self.assertEqual(value['source_sha256'], 'a'*64)
            (package/'libopenssl.mk').write_text('LIBOPENSSL_VERSION = 8.9.11\n')
            with self.assertRaises(ValueError): builder.native_source(package)

    def test_missing_ambiguous_and_unrecognized_source_are_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            package = Path(tmp)
            valid = 'sha256  '+'a'*64+'  openssl-8.9.10.tar.gz\n'
            for recipe, hashes in [('',valid), ('LIBOPENSSL_VERSION = latest\n',valid),
                    ('LIBOPENSSL_VERSION = 8.9.10\n', ''),
                    ('LIBOPENSSL_VERSION = 8.9.10\n', valid*2),
                    ('LIBOPENSSL_VERSION = 8.9.10\n'*2, valid)]:
                with self.subTest(recipe=recipe, hashes=hashes):
                    (package/'libopenssl.mk').write_text(recipe)
                    (package/'libopenssl.hash').write_text(hashes)
                    with self.assertRaises(ValueError): builder.native_source(package)

    def test_real_native_recipe_is_the_only_product_version_source(self):
        value = builder.native_source(builder.ROOT/'buildroot/package/libopenssl')
        self.assertIn('openssl-'+value['version'], (builder.ROOT/'buildroot/package/libopenssl/libopenssl.hash').read_text())
        self.assertEqual(len(value['source_sha256']), 64)


    def test_changed_compiler_flags_cannot_reuse_the_same_cache_identity(self):
        with mock.patch.object(builder.subprocess, 'run', return_value=SimpleNamespace(stdout=b'synthetic toolchain')):
            with mock.patch.dict(builder.os.environ, {'CFLAGS': '-O2'}):
                first = builder.metadata()
            with mock.patch.dict(builder.os.environ, {'CFLAGS': '-O3'}):
                second = builder.metadata()
        self.assertNotEqual(first['cache_key'], second['cache_key'])
        self.assertNotEqual(first['identity'], second['identity'])
