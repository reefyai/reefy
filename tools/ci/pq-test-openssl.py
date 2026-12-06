#!/usr/bin/env python3
"""Build and verify a job-local OpenSSL from the native Buildroot recipe."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import shlex
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[2]


def native_source(package):
    recipe = (package/'libopenssl.mk').read_text()
    versions = re.findall(r'^LIBOPENSSL_VERSION = ([0-9]+\.[0-9]+\.[0-9]+)$', recipe, re.M)
    if len(versions) != 1:
        raise ValueError('Native OpenSSL recipe has no unique supported version')
    version = versions[0]
    hashes = (package/'libopenssl.hash').read_text()
    matches = re.findall(r'^sha256\s+([0-9a-f]{64})\s+openssl-'+re.escape(version)+r'\.tar\.gz$', hashes, re.M)
    if len(matches) != 1:
        raise ValueError('Native OpenSSL source has no unique SHA-256')
    return dict(version=version, source_sha256=matches[0],
        recipe_sha256=hashlib.sha256((recipe+'\n'+hashes).encode()).hexdigest())


def metadata(prefix=None):
    source = native_source(ROOT/'buildroot/package/libopenssl')
    commands = [shlex.split(os.environ.get('CC', 'cc'))+['--version'], ['ldd', '--version']]
    compiler = b'\n'.join(subprocess.run(command, check=True, capture_output=True).stdout for command in commands)
    build_environment = {key: os.environ[key] for key in (
        'CC', 'CXX', 'CFLAGS', 'CXXFLAGS', 'CPPFLAGS', 'LDFLAGS', 'AR', 'ARFLAGS',
        'RANLIB', 'NM', 'LD', 'CROSS_COMPILE') if key in os.environ}
    identity = dict(schema=1, **source, architecture=platform.machine(), build_environment=build_environment,
        compiler_sha256=hashlib.sha256(compiler).hexdigest(),
        builder_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        configure=['linux-x86_64', 'no-shared', 'no-tests'])
    key = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    base = Path(os.environ.get('RUNNER_TEMP', tempfile.gettempdir()))
    prefix = Path(prefix) if prefix else base/('reefy-test-openssl-'+source['version']+'-'+key[:12])
    return dict(**source, identity=identity, cache_key=key, prefix=str(prefix.resolve()))


def probe(prefix):
    env = dict(os.environ, OPENSSL_CONF=str(prefix/'ssl/openssl.cnf'))
    executable = str(prefix/'bin/openssl')
    with tempfile.TemporaryDirectory(prefix='reefy-openssl-probe-') as temporary:
        root = Path(temporary)
        for args in (['genpkey', '-algorithm', 'ML-DSA-65', '-out', str(root/'probe.key')],
                     ['req', '-new', '-key', str(root/'probe.key'), '-subj', '/O=Reefy/CN=synthetic-ci-probe', '-out', str(root/'probe.csr')],
                     ['req', '-in', str(root/'probe.csr'), '-verify', '-noout']):
            result = subprocess.run([executable, *args], env=env, check=True, capture_output=True, timeout=30)
            print((result.stdout+result.stderr).decode(), end='')


def prepare(info, jobs=4):
    if platform.system() != 'Linux' or platform.machine() != 'x86_64':
        raise RuntimeError('This test runtime requires its qualified Linux x86-64 build environment')
    prefix = Path(info['prefix'])
    executable, receipt = prefix/'bin/openssl', prefix/'.source-identity'
    if executable.is_file():
        saved = json.loads(receipt.read_text())
        if saved.get('identity') != info['identity'] or saved.get('binary_sha256') != hashlib.sha256(executable.read_bytes()).hexdigest():
            raise ValueError('OpenSSL cache identity or executable digest mismatch')
        print('Reusing exact-version cached OpenSSL for host crypto tests')
    else:
        if prefix.exists():
            raise ValueError('Refusing to overwrite an incomplete OpenSSL test cache')
        workspace = Path(tempfile.mkdtemp(prefix='reefy-openssl-build-'))
        success = False
        try:
            archive = workspace/'openssl.tar.gz'
            subprocess.run(['curl', '--fail', '--location', '--retry', '3', '--connect-timeout', '15', '--max-time', '180',
                'https://github.com/openssl/openssl/releases/download/openssl-'+info['version']+'/openssl-'+info['version']+'.tar.gz',
                '--output', str(archive)], check=True, timeout=600)
            if hashlib.sha256(archive.read_bytes()).hexdigest() != info['source_sha256']:
                raise ValueError('Native OpenSSL archive hash mismatch')
            subprocess.run(['tar', '-xzf', str(archive), '-C', str(workspace)], check=True)
            source = workspace/('openssl-'+info['version'])
            commands = [('configure', ['./Configure', *info['identity']['configure'], '--prefix='+str(prefix), '--openssldir='+str(prefix/'ssl')]),
                        ('build', ['make', '-j'+str(jobs)]), ('install', ['make', 'install_sw'])]
            for name, command in commands:
                with (workspace/(name+'.log')).open('wb') as log:
                    subprocess.run(command, cwd=source, stdout=log, stderr=subprocess.STDOUT, check=True)
            (prefix/'ssl').mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source/'apps/openssl.cnf', prefix/'ssl/openssl.cnf')
            receipt.write_text(json.dumps(dict(identity=info['identity'], binary_sha256=hashlib.sha256(executable.read_bytes()).hexdigest()), sort_keys=True)+'\n')
            logs = prefix/'.build-logs'; logs.mkdir()
            for log in workspace.glob('*.log'):
                shutil.copyfile(log, logs/log.name)
            success = True
        finally:
            if success:
                shutil.rmtree(workspace)
            else:
                print('OpenSSL build failure evidence retained at '+str(workspace))
    result = subprocess.run([str(executable), 'version'], check=True, capture_output=True, text=True, timeout=30)
    if not result.stdout.startswith('OpenSSL '+info['version']+' '):
        raise ValueError('Cached OpenSSL executable has the wrong version')
    print(result.stdout, end='')
    probe(prefix)
    # Never publish a runtime until its source, binary and real crypto pass.
    for variable, content in [('GITHUB_PATH', str(prefix/'bin')+'\n'),
                              ('GITHUB_ENV', 'OPENSSL_CONF='+str(prefix/'ssl/openssl.cnf')+'\n')]:
        if os.environ.get(variable):
            with Path(os.environ[variable]).open('a') as output:
                output.write(content)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--prefix', type=Path)
    parser.add_argument('--metadata', action='store_true')
    parser.add_argument('--jobs', type=int, default=4)
    args = parser.parse_args()
    if not 1 <= args.jobs <= 32:
        parser.error('jobs must be between 1 and 32')
    info = metadata(args.prefix)
    if args.metadata:
        print(json.dumps(info, sort_keys=True))
    else:
        prepare(info, args.jobs)


if __name__ == '__main__':
    main()
