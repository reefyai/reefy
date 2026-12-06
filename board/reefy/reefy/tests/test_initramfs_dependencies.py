"""Required ELF dlopen notes, real loader closure, and bounded file inventory."""
import importlib.util
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest

SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
spec = importlib.util.spec_from_file_location('initramfs_copy',
    Path(os.environ.get('REEFY_INITRAMFS_COPIER', SCRIPTS / 'copy_initramfs_tools.py')))
copy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(copy)


def note(entries, endian='<', kind=0x407c0c0c):
    data = json.dumps(entries).encode() + b'\0'
    return struct.pack(endian + 'III', 4, len(data), kind) + b'FDO\0' + data + b'\0' * (-len(data) % 4)


class MetadataTests(unittest.TestCase):
    def test_merged_notes_alternatives_and_optional_features(self):
        for endian in ('<', '>'):
            for kind in (0x407c0c0a, 0x407c0c0c):
                data = note([{'soname':['libabsent.so.2','librequired.so.1'],'priority':'required'},
                             {'soname':['liboptional.so.1'],'priority':'suggested'}],endian,kind)
                data += note([{'soname':['libdefault.so.1']}],endian,kind)
                data += note([{'soname':['libsecond.so.1'],'priority':'required'}],endian,kind)
                self.assertEqual(copy.required_notes(data,endian),
                    [['libabsent.so.2','librequired.so.1'],['libsecond.so.1']])

    def test_malformed_notes_and_metadata_fail_closed(self):
        for data in (b'nonzero', note([])[:-3], note({'soname':['libx.so']}),
                     note([{'soname':[],'priority':'required'}]),
                     note([{'soname':['../host.so'],'priority':'required'}]),
                     note([{'soname':['libx.so'],'priority':'unknown'}])):
            with self.subTest(data=data), self.assertRaises((ValueError,UnicodeError)):
                copy.required_notes(data,'<')

    def test_duplicate_json_keys_are_rejected(self):
        with self.assertRaises(ValueError):
            json.loads('{"soname":["a"],"soname":["b"]}',object_pairs_hook=copy.unique_object)

    def test_complete_inventory_accounts_for_payload_and_aliases(self):
        spec = importlib.util.spec_from_file_location('initramfs_inventory', SCRIPTS / 'initramfs_inventory.py')
        inventory = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(inventory)
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)/'root';(root/'usr/lib').mkdir(parents=True)
            (root/'usr/lib/library.so').write_bytes(b'synthetic native library')
            (root/'lib').symlink_to('usr/lib')
            (root/'rootfs.squashfs.verity').write_bytes(b'synthetic protected root')
            archive=Path(tmp)/'rootfs.cpio';archive.write_bytes(b'synthetic cpio')
            report=inventory.inventory(root,archive)
            self.assertEqual(report['total_file_bytes'],len(b'synthetic native library')+len(b'synthetic protected root'))
            self.assertEqual(report['cpio_bytes'],len(b'synthetic cpio'))
            self.assertEqual(next(r for r in report['files'] if r['path']=='/lib'),
                dict(path='/lib',kind='symlink',target='usr/lib',bytes=0))


@unittest.skipUnless(sys.platform=='linux' and os.geteuid()==0 and shutil.which('gcc')
                     and shutil.which('readelf') and shutil.which('chroot'),
                     'requires disposable native Linux root with ELF tools')
class RuntimeTests(unittest.TestCase):
    def fixture(self, base):
        root, dest = base/'target', base/'initramfs'
        (root/'usr/lib').mkdir(parents=True);(root/'usr/bin').mkdir()
        (root/'lib').symlink_to('/usr/lib');(root/'lib64').symlink_to('lib')
        (base/'base.c').write_text('int fixture_base(void) { return 42; }\n')
        (base/'runtime.c').write_text('extern int fixture_base(void); int fixture_value(void) { return fixture_base(); }\n')
        subprocess.run(['gcc','-shared','-fPIC',str(base/'base.c'),'-Wl,-soname,libfixture-base.so.1',
                        '-o',str(root/'usr/lib/libfixture-base.so.1')],check=True)
        subprocess.run(['gcc','-shared','-fPIC',str(base/'runtime.c'),'-L'+str(root/'usr/lib'),
                        '-l:libfixture-base.so.1','-Wl,-rpath,/lib64,-soname,libfixture-runtime.so.1',
                        '-o',str(root/'usr/lib/libfixture-runtime.so.1')],check=True)
        metadata=json.dumps([{'soname':['libfixture-absent.so.2','libfixture-runtime.so.1'],'priority':'required'},
                             {'soname':['libfixture-optional.so.1'],'priority':'suggested'}])
        code='''#include <stdint.h>
#include <stdio.h>
#include <dlfcn.h>
#define METADATA METADATA_VALUE
static const struct { uint32_t namesz,descsz,type; char name[4]; char data[sizeof(METADATA)]; }
note __attribute__((section(".note.fixture-runtime"),aligned(4),used)) =
{4,sizeof(METADATA),0x407c0c0c,"FDO",METADATA};
int main(void) {
 void *h=dlopen("libfixture-runtime.so.1",RTLD_NOW);
 if(!h) { fprintf(stderr,"DLOPEN_MISSING: %s\\n",dlerror()); return 4; }
 int (*value)(void)=dlsym(h,"fixture_value");
 return !value || value()!=42;
}
'''.replace('METADATA_VALUE',json.dumps(metadata))
        (base/'main.c').write_text(code)
        program=root/'usr/bin/probe'
        subprocess.run(['gcc',str(base/'main.c'),'-ldl','-Wl,-rpath,/lib64,-z,nodefaultlib',
                        '-o',str(program)],check=True)
        headers=subprocess.check_output(['readelf','-l',str(program)],text=True)
        interpreter=copy.re.search(r'Requesting program interpreter: ([^\]]+)',headers)[1]
        shutil.copy2(interpreter,root/'usr/lib'/Path(interpreter).name)
        libc=subprocess.check_output(['gcc','-print-file-name=libc.so.6'],text=True).strip()
        shutil.copy2(libc,root/'usr/lib/libc.so.6')
        # An optional installed library must not sneak into the early image.
        shutil.copy2(root/'usr/lib/libfixture-base.so.1',root/'usr/lib/libfixture-optional.so.1')
        return root,dest

    def test_required_dlopen_and_transitive_libraries_work_in_chroot(self):
        with tempfile.TemporaryDirectory() as tmp:
            root,dest=self.fixture(Path(tmp))
            before={str(p.relative_to(root)):p.read_bytes() for p in (root/'usr/lib').iterdir()}
            copy.copy_tools(root,dest,'readelf',['/usr/bin/probe'])
            result=subprocess.run(['chroot',str(dest),'/usr/bin/probe'],capture_output=True,text=True)
            self.assertEqual(result.returncode,0,result.stderr)
            self.assertFalse((dest/'usr/lib/libfixture-optional.so.1').exists())
            self.assertEqual(before,{str(p.relative_to(root)):p.read_bytes() for p in (root/'usr/lib').iterdir()})

    def test_missing_required_runtime_library_stops_assembly(self):
        with tempfile.TemporaryDirectory() as tmp:
            root,dest=self.fixture(Path(tmp));(root/'usr/lib/libfixture-runtime.so.1').unlink()
            with self.assertRaises(FileNotFoundError):
                copy.copy_tools(root,dest,'readelf',['/usr/bin/probe'])

    def test_report_matches_actual_files_and_sizes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root,dest=self.fixture(Path(tmp));report={}
            copy.copy_tools(root,dest,'readelf',['/usr/bin/probe'],report=report)
            self.assertEqual(report['total_file_bytes'],sum(p.stat().st_size for p in dest.rglob('*') if p.is_file()))
            self.assertEqual({r['path'] for r in report['files']},{'/'+str(p.relative_to(dest)) for p in dest.rglob('*') if p.is_file()})
            runtime=next(r for r in report['files'] if r['path'].endswith('/libfixture-runtime.so.1'))
            self.assertTrue(any('required dlopen' in reason for reason in runtime['reasons']))


if __name__=='__main__':
    unittest.main()
