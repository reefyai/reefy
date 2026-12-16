"""Intel Xe engine busy time via the Linux DRM and perf UAPIs.

Python has no perf_event_open wrapper. Keep the ABI bindings here until
the firmware ships a library exposing Xe engine discovery and PMU reads.
"""

import ctypes
import fcntl
import os
import re
import struct
import time
from contextlib import ExitStack
from pathlib import Path

# include/uapi/drm/xe_drm.h: _IOWR('d', DRM_COMMAND_BASE + 0, drm_xe_device_query)
_QUERY = struct.Struct('=QIIQQQ')
_QUERY_ENGINES = 0
_IOCTL = 0xc0006440 | (_QUERY.size << 16)
_ENGINE = struct.Struct('=HHH2x24x')
_CLASSES = {0: 'render', 1: 'copy', 2: 'video', 3: 'enhance', 4: 'compute'}
_PMU = Path('/sys/bus/event_source/devices')
_GROUP = struct.Struct('=QQQ')  # PERF_FORMAT_GROUP: count, leader, sibling


def _engines(card):
    with open('/dev/dri/' + card, 'rb', buffering=0) as drm:
        query = bytearray(_QUERY.size)
        fcntl.ioctl(drm, _IOCTL, query)
        size = _QUERY.unpack(query)[2]
        if not 8 <= size <= 65536:
            raise ValueError('invalid Xe engine query size')
        data = ctypes.create_string_buffer(size)
        _QUERY.pack_into(query, 0, 0, _QUERY_ENGINES, size, ctypes.addressof(data), 0, 0)
        fcntl.ioctl(drm, _IOCTL, query)
    count, = struct.unpack_from('=I', data)
    if size != 8 + count * _ENGINE.size:
        raise ValueError('unexpected Xe engine layout')
    return list(_ENGINE.iter_unpack(data.raw[8:]))


def _configs(pci):
    pmu = _PMU / ('xe_' + pci.replace(':', '_'))
    kind = int((pmu / 'type').read_text())
    fields = {}
    for name in ('gt', 'engine_class', 'engine_instance', 'event'):
        fmt = (pmu / 'format' / name).read_text().strip()
        match = re.fullmatch(r'config:(\d+)-(\d+)', fmt)
        if not match:
            raise ValueError('unsupported Xe PMU format')
        lo, hi = map(int, match.groups())
        if not 0 <= lo <= hi < 64:
            raise ValueError('invalid Xe PMU range')
        fields[name] = (lo, hi)

    def encode(name, value):
        lo, hi = fields[name]
        if not 0 <= value < 1 << (hi - lo + 1):
            raise ValueError('Xe PMU field overflow')
        return value << lo

    def event(name):
        key, _, value = (pmu / 'events' / name).read_text().partition('=')
        if key != 'event':
            raise ValueError('unsupported Xe PMU event')
        return encode(key, int(value, 0))

    active = event('engine-active-ticks')
    total = event('engine-total-ticks')

    def pair(cls, instance, gt):
        base = (encode('gt', gt) | encode('engine_class', cls)
                | encode('engine_instance', instance))
        return kind, base | active, base | total
    return pair


def _open(kind, config, leader=-1):
    number = {'x86_64': 298, 'aarch64': 241}.get(os.uname().machine)
    if number is None:
        raise OSError('unsupported perf_event_open architecture')
    # perf_event_attr v0, counting only, PERF_FORMAT_GROUP, PERF_FLAG_FD_CLOEXEC.
    attr = struct.pack('=IIQQQQ24x', kind, 64, config, 0, 0, 8)
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    fd = libc.syscall(number, attr, -1, 0, leader, 8)
    if fd < 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))
    return fd


def _ticks(fd):
    count, active, total = _GROUP.unpack(os.read(fd, _GROUP.size))
    if count != 2:
        raise ValueError('incomplete Xe PMU group')
    return active, total


def collect(cards, warn):
    """Sample all cards together. Holding Xe events open pins runtime power."""
    samples = []
    pending = []
    peaks = {}
    with ExitStack() as stack:
        for card, labels in cards:
            try:
                pair = _configs(labels['pci'])
                engines = _engines(card)
            except (OSError, ValueError) as exc:
                warn('xe-' + card, f'{card} engine metrics unavailable: {exc}')
                continue
            for cls, instance, gt in engines:
                if cls not in _CLASSES:
                    continue
                try:
                    kind, active, total = pair(cls, instance, gt)
                    fd = _open(kind, active)
                    stack.callback(os.close, fd)
                    stack.callback(os.close, _open(kind, total, fd))
                    start = _ticks(fd)
                except (OSError, ValueError, struct.error) as exc:
                    warn('xe-' + card, f'{card} engine counters unavailable: {exc}')
                    continue
                detail = dict(labels, gt=f'gt{gt}', engine=_CLASSES[cls], instance=str(instance))
                pending.append((card, labels, detail, fd, [start]))
        if not pending:
            return []
        # Share one second across every engine. Keep failed reads as gaps
        # so that a longer interval never counts as a single short sample.
        for _ in range(5):
            time.sleep(0.2)
            for card, _, _, fd, readings in pending:
                try:
                    readings.append(_ticks(fd))
                except (OSError, ValueError, struct.error) as exc:
                    warn('xe-' + card, f'{card} engine read failed: {exc}')
                    readings.append(None)
        for card, labels, detail, fd, readings in pending:
            values = []
            for start, end in zip(readings, readings[1:]):
                if start is None or end is None:
                    continue
                busy, elapsed = end[0] - start[0], end[1] - start[1]
                if elapsed > 0 and 0 <= busy <= elapsed:
                    values.append(100.0 * busy / elapsed)
            if len(values) < 3:
                continue
            # Trim one extreme at each end to reject isolated spikes and dips.
            middle = sorted(values)[1:-1]
            value = sum(middle) / len(middle)
            samples.append(dict(name='reefy_gpu_engine_util_pct', labels=detail, value=value))
            if card not in peaks or value > peaks[card]['value']:
                peaks[card] = dict(name='reefy_gpu_util_pct', labels=labels, value=value)
    return samples + list(peaks.values())
