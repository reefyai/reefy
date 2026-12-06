#!/usr/bin/env python3
"""Record the assembled early image's files, symlinks and byte sizes."""
import json
from pathlib import Path
import sys


def inventory(root, archive):
    files = []
    for path in sorted(root.rglob('*')):
        name = '/' + str(path.relative_to(root))
        if path.is_symlink():
            files.append(dict(path=name,kind='symlink',target=str(path.readlink()),bytes=0))
        elif path.is_file():
            files.append(dict(path=name,kind='file',bytes=path.stat().st_size))
    return dict(schema=1,files=files,total_file_bytes=sum(row['bytes'] for row in files),
                cpio_bytes=archive.stat().st_size)


if __name__=='__main__':
    root,archive,report=map(Path,sys.argv[1:])
    data=inventory(root,archive)
    report.write_text(json.dumps(data,indent=2,sort_keys=True)+'\n')
    print(f'Initramfs inventory: {len(data["files"])} entries, {data["total_file_bytes"]} file bytes, '
          f'{data["cpio_bytes"]} cpio bytes; {report.name}')
