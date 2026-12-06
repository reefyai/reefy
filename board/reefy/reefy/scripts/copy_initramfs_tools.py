#!/usr/bin/env python3
"""Copy target ELF executables and their dependency closure, without executing them."""
import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import struct


def resolve(root, logical):
    logical = os.path.normpath('/' + str(logical).lstrip('/'))
    parts = list(PurePosixPath(logical).parts[1:])
    current = root
    links = 0
    while parts:
        current = current / parts.pop(0)
        if current.is_symlink():
            links += 1
            if links > 40:
                raise ValueError('symlink loop in target tools')
            dest = os.readlink(current)
            relative = (PurePosixPath(dest) if dest.startswith('/') else
                        PurePosixPath('/') / current.parent.relative_to(root) / dest)
            normal = os.path.normpath(str(relative))
            current = root
            parts = list(PurePosixPath(normal).parts[1:]) + parts
    return current


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f'duplicate dlopen metadata key: {key}')
        result[key] = value
    return result


def required_notes(data, endian):
    """Read merged, four-byte-aligned FDO notes, including native systemd notes."""
    result, offset = [], 0
    while offset < len(data):
        if not any(data[offset:]):
            break
        if offset + 12 > len(data):
            raise ValueError('truncated ELF note header')
        namesz, descsz, kind = struct.unpack_from(endian + 'III', data, offset)
        name_start = offset + 12
        desc_start = (name_start + namesz + 3) & ~3
        end = desc_start + descsz
        if name_start + namesz > len(data) or end > len(data):
            raise ValueError('truncated ELF note payload')
        owner = data[name_start:name_start + namesz]
        offset = (end + 3) & ~3
        # UAPI.12 and the newer note identifier emitted by native systemd.
        if owner != b'FDO\0' or kind not in (0x407c0c0a, 0x407c0c0c):
            continue
        payload = data[desc_start:end]
        if not payload.endswith(b'\0'):
            raise ValueError('unterminated dlopen metadata')
        entries = json.loads(payload[:-1].decode('utf-8'), object_pairs_hook=unique_object)
        if not isinstance(entries, list):
            raise ValueError('dlopen metadata must be an array')
        for entry in entries:
            if not isinstance(entry, dict):
                raise ValueError('invalid dlopen dependency')
            names = entry.get('soname')
            if (not isinstance(names, list) or not names
                    or any(not isinstance(n, str) or not n or '/' in n
                           or n in ('.', '..') or any(ord(c) < 32 for c in n) for n in names)):
                raise ValueError('invalid dlopen soname alternatives')
            priority = entry.get('priority', 'recommended')
            if priority not in ('required', 'recommended', 'suggested'):
                raise ValueError('invalid dlopen dependency priority')
            if priority == 'required':
                result.append(names)
    return result


def required_dlopen(source, readelf):
    with source.open('rb') as stream:
        identity = stream.read(6)
    if identity[:4] != b'\x7fELF':
        return []  # The ordinary readelf invocation rejects non-ELF inputs.
    if len(identity) != 6 or identity[5] not in (1, 2):
        raise ValueError('unsupported ELF byte order')
    endian = '<' if identity[5] == 1 else '>'
    sections = subprocess.run([readelf, '-W', '-S', str(source)],
                              check=True, capture_output=True, text=True).stdout
    result = []
    # Do not assume the section name: linkers may merge or rename note sections.
    for name in re.findall(r'^\s*\[\s*\d+\]\s+(\S+)\s+NOTE\s', sections, re.M):
        dump = subprocess.run([readelf, '--hex-dump=' + name, str(source)],
                              check=True, capture_output=True, text=True).stdout
        raw = bytearray()
        for line in dump.splitlines():
            if not re.match(r'^\s*0x[0-9a-fA-F]+\s', line):
                continue
            # Hex groups precede the separately padded printable column.
            columns = line.strip().split('  ', 1)[0].split()[1:5]
            if not 1 <= len(columns) <= 4 or any(not re.fullmatch(r'[0-9a-fA-F]{8}', c) for c in columns):
                raise ValueError('unrecognized readelf note dump')
            raw.extend(bytes.fromhex(''.join(columns)))
        result.extend(required_notes(bytes(raw), endian))
    return result


def copy_tools(root, destination, readelf, tools, report=None):
    root, destination = Path(root).resolve(), Path(destination).resolve()
    # Match the target's library aliases. Flattening /lib64 into a separate
    # directory breaks loaders whose native search path uses /lib64 while the
    # dependency resolver found the same library through /lib -> /usr/lib.
    for logical in ('/lib', '/lib64', '/usr/lib', '/usr/lib64'):
        source = root / logical.lstrip('/')
        if not source.is_symlink():
            continue
        target = os.readlink(source)
        absolute = os.path.normpath(str(PurePosixPath(logical).parent / target))
        relative = os.path.relpath(absolute, str(PurePosixPath(logical).parent))
        output = destination / logical.lstrip('/')
        output.parent.mkdir(parents=True, exist_ok=True)
        if output.is_symlink() and output.readlink() == Path(relative):
            continue
        output.symlink_to(relative)
    pending = list(tools)
    copied = set()
    reasons = {name: {'tool'} for name in tools}
    entries = {}
    while pending:
        logical = pending.pop()
        if logical in copied:
            continue
        source = resolve(root, logical)
        if not source.is_file():
            raise FileNotFoundError(f'missing initramfs dependency {logical}')
        output = resolve(destination, logical)
        output.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, output)
        copied.add(logical)
        physical = '/' + str(output.relative_to(destination))
        entries.setdefault(physical, dict(path=physical, bytes=output.stat().st_size,
                           sha256=hashlib.sha256(output.read_bytes()).hexdigest(), logical_paths=[]))['logical_paths'].append(logical)
        result = subprocess.run([readelf, '-l', '-d', str(source)],
                                check=True, capture_output=True, text=True)
        interpreter = re.search(r'Requesting program interpreter: ([^\]]+)', result.stdout)
        if interpreter:
            pending.append(interpreter[1])
            reasons.setdefault(interpreter[1], set()).add('interpreter of ' + logical)
        origin = '/' + str(source.parent.relative_to(root))
        search = []
        for value in re.findall(r'\((?:RUNPATH|RPATH)\).*?\[([^\]]+)\]', result.stdout):
            for directory in value.split(':'):
                directory = directory.replace('${ORIGIN}', origin).replace('$ORIGIN', origin)
                if '$' in directory or not directory.startswith('/'):
                    raise ValueError(f'unsupported target library search path: {directory}')
                search.append(os.path.normpath(directory))
        search += ['/lib', '/usr/lib', '/lib64', '/usr/lib64']
        dependencies = [([name], 'linked dependency of ' + logical)
                        for name in re.findall(r'\(NEEDED\).*?\[([^\]]+)\]', result.stdout)]
        dependencies += [(names, 'required dlopen dependency of ' + logical)
                         for names in required_dlopen(source, readelf)]
        for names, reason in dependencies:
            candidates = [f'{directory}/{name}' for name in names for directory in search]
            selected = next((p for p in candidates if resolve(root, p).is_file()), None)
            if selected is None:
                raise FileNotFoundError(f'unresolved dependency alternatives {names} for {logical}')
            reasons.setdefault(selected, set()).add(reason)
            pending.append(selected)
    if report is not None:
        for entry in entries.values():
            entry['logical_paths'].sort()
            entry['reasons'] = sorted({r for path in entry['logical_paths'] for r in reasons[path]})
        report.update(schema=1, files=sorted(entries.values(), key=lambda row: row['path']),
                      total_file_bytes=sum(row['bytes'] for row in entries.values()),
                      policy='linked and required dlopen dependencies; optional features excluded')
    return sorted(copied)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('target', type=Path)
    parser.add_argument('initramfs', type=Path)
    parser.add_argument('--readelf', required=True)
    parser.add_argument('tools', nargs='+')
    args = parser.parse_args()
    report = {}
    copy_tools(args.target, args.initramfs, args.readelf, args.tools, report=report)
    path = args.initramfs.parent / 'initramfs-dependencies.json'
    path.write_text(json.dumps(report, indent=2, sort_keys=True) + '\n')
    print(f'Initramfs dependencies: {len(report["files"])} files, {report["total_file_bytes"]} bytes; {path.name}')
