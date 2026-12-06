"""Exercise scoped warm-package refresh using a real make target and sentinel outputs."""
import importlib.util
from pathlib import Path
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location('ansible_cache', ROOT / 'tools/ci/ansible-build-cache.py')
cache = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cache)


class AnsibleCacheTests(unittest.TestCase):
    def test_scoped_refresh_preserves_unrelated_outputs(self):
        for kind in ('cold', 'matching', 'old-version', 'stale-bound', 'unpatched-wheel', 'missing-metadata'):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as folder:
                repo = Path(folder)
                package = repo / 'package/python-ansible-core'
                package.mkdir(parents=True)
                for name in ('python-ansible-core.mk', '0001-build-relax-wheel-requirement.patch'):
                    (package / name).write_bytes((ROOT / 'package/python-ansible-core' / name).read_bytes())
                output = repo / 'output'
                version = cache.re.search(r'VERSION = (\S+)', (package / 'python-ansible-core.mk').read_text())[1]
                tree = output / 'build' / ('python-ansible-core-' + version)
                unrelated = output / 'build/linux-synthetic/retained'
                unrelated.parent.mkdir(parents=True)
                unrelated.write_text('compiled output')
                old = output / 'build/python-ansible-core-0.0.0'
                old.mkdir(); (old / '.stamp_patched').touch()
                if kind not in ('cold', 'old-version'):
                    tree.mkdir(); (tree / '.stamp_patched').touch()
                    if kind != 'missing-metadata':
                        line = cache.re.search(r'^\+(requires = .*)$', (package / '0001-build-relax-wheel-requirement.patch').read_text(), cache.re.M)[1]
                        if kind == 'stale-bound': line = line.replace('84.2.1', '82.0.0')
                        if kind == 'unpatched-wheel': line = line.replace('wheel >=', 'wheel ==')
                        (tree / 'pyproject.toml').write_text('[build-system]\n' + line + '\n')
                (repo / 'buildroot').mkdir()
                (repo / 'buildroot/Makefile').write_text('python-ansible-core-dirclean:\n\trm -rf "$(O)/build/python-ansible-core-' + version + '"\n')
                changed = cache.refresh(repo, output)
                self.assertEqual(changed, kind in ('stale-bound', 'unpatched-wheel', 'missing-metadata'))
                self.assertEqual(unrelated.read_text(), 'compiled output')
                self.assertTrue(old.is_dir())
                if changed: self.assertFalse(tree.exists())
                elif kind == 'matching': self.assertTrue((tree / '.stamp_patched').exists())


if __name__ == '__main__':
    unittest.main()
