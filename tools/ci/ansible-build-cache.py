#!/usr/bin/env python3
"""Refresh only the selected Ansible package when patched build metadata is stale."""
import argparse
from pathlib import Path
import re
import subprocess
import tomllib


def refresh(repo, output):
    package = repo / 'package/python-ansible-core'
    version = re.search(r'^PYTHON_ANSIBLE_CORE_VERSION = (\S+)$',
                        (package / 'python-ansible-core.mk').read_text(), re.M)[1]
    tree = output / 'build' / ('python-ansible-core-' + version)
    if not (tree / '.stamp_patched').is_file():
        return False
    patch = (package / '0001-build-relax-wheel-requirement.patch').read_text()
    expected = tomllib.loads(re.search(r'^\+(requires = .*)$', patch, re.M)[1])['requires']
    try:
        actual = tomllib.loads((tree / 'pyproject.toml').read_text())['build-system']['requires']
    except (OSError, KeyError, tomllib.TOMLDecodeError):
        actual = None
    if actual == expected:
        return False
    subprocess.run(['make', 'O=' + str(output.resolve()), 'python-ansible-core-dirclean'],
                   cwd=repo / 'buildroot', check=True)
    return True


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    refresh(Path(__file__).resolve().parents[2], args.output)
