#!/usr/bin/env python3
"""Invalidate cached Python builds when the firmware TLS binding patch changes."""
import argparse
import hashlib
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[2]
PATCH = ROOT/'board/reefy/reefy/patches/python3/0001-private-openssl-tls-policy-setters.patch'
METHODS = (b'_set_groups', b'_set_ciphersuites', b'_set_signature_algorithms', b'_get_negotiated_group')


def refresh(output, verify=False):
    fingerprint = hashlib.sha256(PATCH.read_bytes()).hexdigest()
    marker = output/'.reefy-python-tls-policy'
    if verify:
        libraries = list((output/'target/usr/lib').glob('python*/lib-dynload/_ssl*.so'))
        if len(libraries) != 1 or any(name not in libraries[0].read_bytes() for name in METHODS):
            raise RuntimeError('Installed target Python lacks mandatory TLS policy bindings')
        if not marker.exists() or marker.read_text().strip() != fingerprint:
            raise RuntimeError('Python TLS policy inputs were not refreshed')
        print('Verified installed Python TLS policy bindings')
        return
    sources = list((output/'build').glob('python3-*/Modules/_ssl.c'))
    present = len(sources) == 1 and 'reefy_context_policy' in sources[0].read_text()
    if not marker.exists() or marker.read_text().strip() != fingerprint or not present:
        subprocess.run(['make', 'O='+str(output), 'python3-dirclean', 'host-python3-dirclean'],
                       cwd=ROOT/'buildroot', check=True)
        marker.write_text(fingerprint+'\n')
        print('Refreshed Python for changed native TLS policy')
    else:
        print('Python native TLS policy inputs unchanged')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    parser.add_argument('--verify', action='store_true')
    args = parser.parse_args()
    refresh(args.output.resolve(), args.verify)
