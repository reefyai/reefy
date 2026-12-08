"""Exercise restored real OpenSSL caches without network or compiler access."""
from pathlib import Path
import os
import json
import shutil
import subprocess
import tempfile
import unittest

SCRIPT=Path(__file__).with_name('prepare-pq-test-openssl.sh')
BUILDER=SCRIPT.parents[1].parent/'tools/ci/pq-test-openssl.py'
INFO=json.loads(subprocess.check_output(['python3',str(BUILDER),'--metadata']))
VERSION=INFO['version']


class OpenSSLCacheTests(unittest.TestCase):
    def setUp(self):
        original=Path(INFO['prefix'])
        self.assertTrue((original/'bin/openssl').is_file(), 'Prepare the real pinned OpenSSL first')
        self.temporary=tempfile.TemporaryDirectory(prefix='reefy-openssl-cache-test-')
        self.addCleanup(self.temporary.cleanup)
        self.root=Path(self.temporary.name)
        self.prefix=self.root/('reefy-test-openssl-'+VERSION)
        (self.prefix/'bin').mkdir(parents=True)
        (self.prefix/'ssl').mkdir()
        for source,destination in ((original/'bin/openssl',self.prefix/'bin/openssl'),
            (original/'ssl/openssl.cnf',self.prefix/'ssl/openssl.cnf'),
            (original/'.source-identity',self.prefix/'.source-identity')):
            shutil.copy2(source,destination)
        blocked=self.root/'blocked';blocked.mkdir()
        for name in ('curl','make'):
            path=blocked/name;path.write_text('#!/bin/sh\nexit 83\n');path.chmod(0o755)
        self.env=dict(os.environ,RUNNER_TEMP=str(self.root),
            GITHUB_PATH=str(self.root/'github-path'),GITHUB_ENV=str(self.root/'github-env'),
            PATH=str(blocked)+os.pathsep+os.environ['PATH'],TMPDIR=str(self.root))

    def run_script(self):
        return subprocess.run(['bash',str(SCRIPT),'--prefix',str(self.prefix)],env=self.env,capture_output=True,text=True,timeout=30)

    def assert_not_published(self,result):
        self.assertNotEqual(result.returncode,0)
        self.assertFalse((self.root/'github-path').exists())
        self.assertFalse((self.root/'github-env').exists())
        self.assertEqual(list(self.root.glob('reefy-openssl-probe-*/probe.*')),[])

    def test_relocated_real_cache_skips_download_and_build_but_verifies_csr(self):
        before=(self.prefix/'bin/openssl').read_bytes()
        result=self.run_script()
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertIn('Reusing exact-version cached OpenSSL',result.stdout)
        self.assertIn('verify OK',result.stdout+result.stderr)
        self.assertEqual((self.prefix/'bin/openssl').read_bytes(),before)
        self.assertEqual((self.root/'github-path').read_text(),str(self.prefix/'bin')+'\n')
        self.assertEqual((self.root/'github-env').read_text(),'OPENSSL_CONF='+str(self.prefix/'ssl/openssl.cnf')+'\n')
        self.assertEqual(list(self.root.glob('reefy-openssl-probe-*/probe.*')),[])

    def test_missing_source_identity_is_refused(self):
        (self.prefix/'.source-identity').unlink()
        self.assert_not_published(self.run_script())

    def test_mismatched_source_identity_is_refused(self):
        (self.prefix/'.source-identity').write_text('synthetic wrong source\n')
        self.assert_not_published(self.run_script())

    def test_incomplete_cache_is_preserved_and_refused(self):
        (self.prefix/'bin/openssl').unlink()
        self.assert_not_published(self.run_script())
        self.assertTrue((self.prefix/'.source-identity').exists())

    def test_wrong_executable_version_is_refused(self):
        executable=self.prefix/'bin/openssl'
        executable.write_text('#!/bin/sh\necho "OpenSSL 0.0.0 synthetic"\n')
        executable.chmod(0o755)
        self.assert_not_published(self.run_script())

    def test_real_crypto_probe_failure_does_not_publish_cached_runtime(self):
        (self.prefix/'ssl/openssl.cnf').write_text('synthetic invalid OpenSSL configuration\n')
        self.assert_not_published(self.run_script())


if __name__=='__main__':
    unittest.main()
