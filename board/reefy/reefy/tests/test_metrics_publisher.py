"""Unit tests for the standalone reefy-metrics-publisher script."""

import ctypes
import importlib.machinery
import importlib.util
import json
import os
import struct
import sys
import tempfile
import types
import unittest
from io import StringIO
from pathlib import Path
from unittest import mock


PUBLISHER_PATH = os.path.join(os.path.dirname(__file__), '..',
                              'rootfs-overlay', 'usr', 'bin',
                              'reefy-metrics-publisher')


class MqttIdentityTests(unittest.TestCase):
    def setUp(self):
        self.publisher = _load_publisher()

    def test_mqtt_client_id_is_unique_per_device(self):
        first = self.publisher.mqtt_client_id(
            '11111111-1111-4111-8111-111111111111')
        second = self.publisher.mqtt_client_id(
            '22222222-2222-4222-8222-222222222222')

        self.assertEqual(
            first, 'reefy-metrics-11111111-1111-4111-8111-111111111111')
        self.assertNotEqual(first, second)


def _load_publisher():
    fake_paho = types.ModuleType('paho')
    fake_mqtt_pkg = types.ModuleType('paho.mqtt')
    fake_client = types.ModuleType('paho.mqtt.client')
    fake_client.CallbackAPIVersion = types.SimpleNamespace(VERSION2=2)
    fake_client.Client = object

    old_modules = {
        name: sys.modules.get(name)
        for name in ('paho', 'paho.mqtt', 'paho.mqtt.client')
    }
    sys.modules['paho'] = fake_paho
    sys.modules['paho.mqtt'] = fake_mqtt_pkg
    sys.modules['paho.mqtt.client'] = fake_client
    try:
        loader = importlib.machinery.SourceFileLoader(
            'reefy_metrics_publisher_test', PUBLISHER_PATH)
        spec = importlib.util.spec_from_loader(loader.name, loader)
        module = importlib.util.module_from_spec(spec)
        loader.exec_module(module)
        return module
    finally:
        for name, old in old_modules.items():
            if old is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = old


class NvidiaGpuTests(unittest.TestCase):
    def setUp(self):
        self.publisher = _load_publisher()

    def test_nvidia_power_draw_is_published(self):
        stdout = (
            '0, NVIDIA RTX 6000, 00000000:01:00.0, GPU-abc, '
            '73, 2048, 24576, 64, 42, 187.42\n'
        )
        with mock.patch.object(self.publisher.shutil, 'which',
                               return_value='/usr/bin/nvidia-smi'), \
             mock.patch.object(self.publisher, '_has_nvidia_pci_device',
                               return_value=True), \
             mock.patch.object(self.publisher.subprocess, 'run',
                               return_value=types.SimpleNamespace(
                                   returncode=0, stdout=stdout)):
            samples = self.publisher._collect_nvidia_gpu()

        by_name = {s['name']: s for s in samples}
        self.assertEqual(by_name['reefy_gpu_power_watts']['value'], 187.42)
        self.assertEqual(by_name['reefy_power_watts']['value'], 187.42)
        self.assertEqual(
            by_name['reefy_gpu_power_watts']['labels']['driver'], 'nvidia')
        self.assertEqual(
            by_name['reefy_power_watts']['labels']['source'], 'gpu')
        self.assertEqual(by_name['reefy_gpu_util_pct']['value'], 73.0)
        self.assertEqual(by_name['reefy_gpu_fan_pct']['value'], 42.0)

    def test_nvidia_na_power_does_not_drop_other_metrics(self):
        stdout = (
            '0, NVIDIA RTX 6000, 00000000:01:00.0, GPU-abc, '
            '73, 2048, 24576, 64, N/A, N/A\n'
        )
        with mock.patch.object(self.publisher.shutil, 'which',
                               return_value='/usr/bin/nvidia-smi'), \
             mock.patch.object(self.publisher, '_has_nvidia_pci_device',
                               return_value=True), \
             mock.patch.object(self.publisher.subprocess, 'run',
                               return_value=types.SimpleNamespace(
                                   returncode=0, stdout=stdout)):
            samples = self.publisher._collect_nvidia_gpu()

        names = {s['name'] for s in samples}
        self.assertIn('reefy_gpu_util_pct', names)
        self.assertIn('reefy_gpu_mem_used_pct', names)
        self.assertIn('reefy_gpu_temp_celsius', names)
        self.assertNotIn('reefy_gpu_fan_pct', names)
        self.assertNotIn('reefy_gpu_power_watts', names)
        self.assertNotIn('reefy_power_watts', names)

    def test_no_nvidia_pci_device_skips_nvidia_smi(self):
        with mock.patch.object(self.publisher.shutil, 'which',
                               return_value='/usr/bin/nvidia-smi'), \
             mock.patch.object(self.publisher, '_has_nvidia_pci_device',
                               return_value=False), \
             mock.patch.object(self.publisher.subprocess, 'run') as run:
            samples = self.publisher._collect_nvidia_gpu()

        self.assertEqual(samples, [])
        run.assert_not_called()


class AmdGpuTests(unittest.TestCase):
    def setUp(self):
        self.publisher = _load_publisher()

    def test_amd_metrics_use_existing_dashboard_metric_names(self):
        static = json.dumps({'gpu_data': [{
            'gpu': 0,
            'asic': {
                'market_name': 'AMD Radeon RX Synthetic',
                'asic_serial': '0x1234',
            },
            'bus': {'bdf': '0000:02:00.0'},
        }]})
        metric = json.dumps({'gpu_data': [{
            'gpu': 0,
            'usage': {'gfx_activity': {'value': 73, 'unit': '%'}},
            'mem_usage': {
                'used_vram': {'value': 2048, 'unit': 'MB'},
                'total_vram': {'value': 16384, 'unit': 'MB'},
            },
            'temperature': {'edge': {'value': 64, 'unit': 'C'}},
            'fan': {'usage': {'value': 42, 'unit': '%'}},
            'power': {'socket_power': {'value': 187.42, 'unit': 'W'}},
        }]})
        results = iter([
            types.SimpleNamespace(returncode=0, stdout=static),
            types.SimpleNamespace(returncode=0, stdout=metric),
        ])
        with mock.patch.object(self.publisher.shutil, 'which',
                               return_value='/usr/bin/amd-smi'), \
             mock.patch.object(self.publisher, '_path_exists',
                               return_value=True), \
             mock.patch.object(self.publisher.subprocess, 'run',
                               side_effect=lambda *_args, **_kwargs: next(results)):
            samples = self.publisher._collect_amd_gpu(start_idx=1)

        by_name = {sample['name']: sample for sample in samples}
        labels = by_name['reefy_gpu_util_pct']['labels']
        self.assertEqual(labels, {
            'gpu': '1',
            'name': 'AMD Radeon RX Synthetic',
            'pci': '0000:02:00.0',
            'uuid': '0x1234',
            'driver': 'amdgpu',
        })
        self.assertEqual(by_name['reefy_gpu_util_pct']['value'], 73.0)
        self.assertEqual(
            by_name['reefy_gpu_mem_used_bytes']['value'], 2048 * 1024 * 1024)
        self.assertEqual(
            by_name['reefy_gpu_mem_total_bytes']['value'], 16384 * 1024 * 1024)
        self.assertEqual(by_name['reefy_gpu_mem_used_pct']['value'], 12.5)
        self.assertEqual(by_name['reefy_gpu_temp_celsius']['value'], 64.0)
        self.assertEqual(by_name['reefy_gpu_fan_pct']['value'], 42.0)
        self.assertEqual(by_name['reefy_gpu_power_watts']['value'], 187.42)
        self.assertEqual(by_name['reefy_power_watts']['value'], 187.42)
        self.assertEqual(
            by_name['reefy_power_watts']['labels']['source'], 'gpu')

    def test_amd_collector_skips_when_provider_published_no_cdi(self):
        with mock.patch.object(self.publisher.shutil, 'which',
                               return_value='/usr/bin/amd-smi'), \
             mock.patch.object(self.publisher, '_path_exists',
                               return_value=False), \
             mock.patch.object(self.publisher.subprocess, 'run') as run:
            samples = self.publisher._collect_amd_gpu()

        self.assertEqual(samples, [])
        run.assert_not_called()

    def test_generic_amd_name_uses_pci_model(self):
        result = types.SimpleNamespace(
            returncode=0,
            stdout=('0000:02:00.0 VGA compatible controller: Advanced Micro '
                    'Devices, Inc. [AMD/ATI] Navi 44 '
                    '[Radeon RX 9060 XT] (rev c0)\n'))
        with mock.patch.object(self.publisher.shutil, 'which',
                               return_value='/usr/bin/lspci'), \
             mock.patch.object(self.publisher.subprocess, 'run',
                               return_value=result):
            name = self.publisher._amd_gpu_model(
                '0000:02:00.0', 'AMD Radeon Graphics')

        self.assertEqual(name, 'AMD Radeon RX 9060 XT')

    def test_specific_amd_name_does_not_run_lspci(self):
        with mock.patch.object(self.publisher.subprocess, 'run') as run:
            name = self.publisher._amd_gpu_model(
                '0000:02:00.0', 'AMD Radeon RX Synthetic')

        self.assertEqual(name, 'AMD Radeon RX Synthetic')
        run.assert_not_called()


class IntelXeGpuTests(unittest.TestCase):
    def setUp(self):
        self.publisher = _load_publisher()

    def test_xe_native_samples_ignore_flat_idle_and_skip_missing_pmu(self):
        pub = self.publisher
        card = '/sys/class/drm/card0'
        def listing(path):
            return {'/sys/class/drm': ['card0', 'card1'],
                    card + '/device': ['tile0'],
                    card + '/device/tile0': ['gt1']}.get(path, [])

        # A GT with no new deep idle time can still have idle engines.
        pub._prev_xe_gt_idle = {card + ':tile0:gt1': (100, 0)}
        with (
            mock.patch.object(pub.os, 'listdir', side_effect=listing),
            mock.patch.object(pub.os.path, 'isdir', return_value=True),
            mock.patch.object(pub, '_read_int', return_value=100),
            mock.patch.object(pub, '_pci_id', return_value='synthetic'),
            mock.patch.object(pub, '_driver_name', side_effect=['xe', 'i915']),
            mock.patch.object(pub, '_collect_xe_freqs', return_value=[]),
            mock.patch.object(pub, '_collect_xe_debug_mem', return_value=[]),
            mock.patch.object(pub, '_collect_xe_hwmon', return_value=[
                {'name': 'reefy_gpu_temp_celsius'}, {'name': 'reefy_gpu_power_watts'}
            ]),
        ):
            samples = pub._collect_intel_xe_gpu()
        self.assertEqual([s['name'] for s in samples],
                         ['reefy_gpu_temp_celsius', 'reefy_gpu_power_watts'])

    def test_xe_drm_topology(self):
        xe = self.publisher.xe_metrics

        def ioctl(drm, request, query):
            self.assertEqual(request, 0xc0286440)
            extensions, cmd, size, address, _, _ = struct.unpack('=QIIQQQ', query)
            self.assertEqual((extensions, cmd), (0, 0))
            if not size:
                struct.pack_into('=I', query, 12, 72)
                return
            self.assertEqual(size, 72)
            payload = struct.pack('=I4xHHH26xHHH26x', 2, 2, 3, 1, 4, 1, 0)
            ctypes.memmove(address, payload, len(payload))

        with mock.patch('builtins.open', mock.mock_open()), \
                mock.patch.object(xe.fcntl, 'ioctl', side_effect=ioctl):
            self.assertEqual(xe._engines('card5'), [(2, 3, 1), (4, 1, 0)])

    def test_xe_pmu_pipeline(self):
        xe = self.publisher.xe_metrics
        labels = dict(gpu='1', pci='0000:03:00.0', driver='xe')
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(xe, '_PMU', Path(tmp)):
            pmu = Path(tmp) / 'xe_0000_03_00.0'
            (pmu / 'events').mkdir(parents=True)
            (pmu / 'format').mkdir()
            (pmu / 'type').write_text('57')
            for name, bits in dict(gt='60-63', engine_instance='12-19',
                                   engine_class='20-27', event='0-11').items():
                (pmu / 'format' / name).write_text('config:' + bits + '\n')
            for name, code in [('active', 7), ('total', 9)]:
                (pmu / 'events' / f'engine-{name}-ticks').write_text(f'event=0x{code}\n')
            engines = [(2, 3, 1), (2, 4, 1), (4, 0, 0), (5, 0, 0)]
            counts = [(10 + busy * i, 20 + 100 * i)
                      for i in range(6) for busy in (35, 0, 80)]
            reads = [struct.pack('=QQQ', 2, a, b) for a, b in counts]
            with mock.patch.object(xe, '_engines', return_value=engines), \
                    mock.patch.object(xe, '_open', side_effect=range(10, 16)) as op, \
                    mock.patch.object(xe.os, 'read', side_effect=reads), \
                    mock.patch.object(xe.os, 'close') as close, \
                    mock.patch.object(xe.time, 'sleep') as sleep:
                samples = xe.collect([('card5', labels)], self.fail)
            self.assertEqual(sleep.call_args_list, [mock.call(0.2)] * 5)
            base = (1 << 60) | (2 << 20) | (3 << 12)
            self.assertEqual(op.call_args_list[:2], [
                mock.call(57, base | 7), mock.call(57, base | 9, 10)])
            self.assertEqual(close.call_args_list, [mock.call(i) for i in reversed(range(10, 16))])
            self.assertEqual(samples[-1], dict(name='reefy_gpu_util_pct', labels=labels, value=80))
            self.assertEqual(samples[:-1], [
                dict(name='reefy_gpu_engine_util_pct', value=value,
                     labels=dict(labels, engine=engine, gt=gt, instance=instance))
                for engine, gt, instance, value in [
                    ('video', 'gt1', '3', 35), ('video', 'gt1', '4', 0),
                    ('compute', 'gt0', '0', 80)]])
            (pmu / 'format' / 'gt').write_text('config:bad')
            self.assertEqual(xe.collect([('card5', labels)], mock.Mock()), [])

    def test_xe_average_rejects_isolated_spikes_and_preserves_saturation(self):
        xe = self.publisher.xe_metrics
        for deltas, expected in [
            ([100, 35, 25, 30, 0], 30),
            ([100] * 5, 100),
            ([0] * 5, 0),
            ([110, 40, 40, 40, 0], 40),
            ([110, 110, 110, 40, 40], None),
        ]:
            ticks = [(0, 0)]
            for busy in deltas:
                a, t = ticks[-1]
                ticks.append((a + busy, t + 100))
            with (
                self.subTest(deltas=deltas),
                mock.patch.object(xe, '_configs', return_value=lambda *args: (57, 2, 3)),
                mock.patch.object(xe, '_engines', return_value=[(2, 0, 1)]),
                mock.patch.object(xe, '_open', side_effect=[10, 11]),
                mock.patch.object(xe, '_ticks', side_effect=ticks),
                mock.patch.object(xe.time, 'sleep'),
                mock.patch.object(xe.os, 'close'),
            ):
                samples = xe.collect([('card0', {'pci': 'slot'})], self.fail)
                self.assertEqual([s['value'] for s in samples],
                                 [] if expected is None else [expected, expected])

    def test_xe_invalid_counters_and_partial_open(self):
        xe = self.publisher.xe_metrics
        cards = [('card0', {'pci': 'slot'})]
        for end in [(5, 200), (50, 100), (300, 200), OSError(), struct.error()]:
            with self.subTest(end=end), \
                    mock.patch.object(xe, '_configs', return_value=lambda *args: (57, 2, 3)), \
                    mock.patch.object(xe, '_engines', return_value=[(2, 0, 1), (3, 0, 1)]), \
                    mock.patch.object(xe, '_open', side_effect=[10, PermissionError(), 12, 13]), \
                    mock.patch.object(xe, '_ticks', side_effect=[(10, 100)] + [end] * 5), \
                    mock.patch.object(xe.time, 'sleep'), mock.patch.object(xe.os, 'close') as close:
                self.assertEqual(xe.collect(cards, mock.Mock()), [])
                self.assertEqual(close.call_args_list, [mock.call(13), mock.call(12), mock.call(10)])

    def test_gtt_mm_page_count_total_is_converted_to_bytes(self):
        labels = {'gpu': '0', 'name': 'Intel GPU', 'driver': 'xe'}
        gtt_mm = '  use_type: 1\n  size: 4011285\n  usage: 1977053184\n'

        def fake_open(path, *args, **kwargs):
            if path.endswith('/gtt_mm'):
                return StringIO(gtt_mm)
            raise OSError(path)

        with mock.patch.object(self.publisher, '_path_exists',
                               return_value=True), \
             mock.patch.object(self.publisher, '_pci_id',
                               return_value='0000:00:02.0'), \
             mock.patch.object(self.publisher.os, 'sysconf',
                               return_value=4096), \
             mock.patch('builtins.open', side_effect=fake_open):
            samples = self.publisher._collect_xe_debug_mem(
                '/sys/class/drm/card0', labels)

        by_name = {s['name']: s for s in samples}
        self.assertEqual(
            by_name['reefy_gpu_mem_total_bytes']['value'],
            4011285 * 4096)
        self.assertEqual(
            by_name['reefy_gpu_mem_used_bytes']['value'],
            1977053184.0)
        self.assertAlmostEqual(
            by_name['reefy_gpu_mem_used_pct']['value'],
            1977053184.0 / (4011285 * 4096) * 100)

    def test_rapl_uncore_power_emits_on_second_sample(self):
        self.publisher._prev_xe_energy = {
            '/sys/class/powercap/intel-rapl:0:1/energy_uj': (1000000.0, 10.0)
        }

        def fake_listdir(path):
            if path == '/sys/class/powercap':
                return ['intel-rapl:0:1']
            return []

        def fake_open(path, *args, **kwargs):
            if path.endswith('/name'):
                return StringIO('uncore\n')
            raise OSError(path)

        def fake_read_float(path):
            if path.endswith('/energy_uj'):
                return 16000000.0
            return None

        labels = {'gpu': '0', 'name': 'Intel GPU', 'driver': 'xe'}
        with mock.patch.object(self.publisher.time, 'time',
                               return_value=20.0), \
             mock.patch.object(self.publisher.os.path, 'isdir',
                               return_value=True), \
             mock.patch.object(self.publisher.os, 'listdir',
                               side_effect=fake_listdir), \
             mock.patch.object(self.publisher, '_read_float',
                               side_effect=fake_read_float), \
             mock.patch('builtins.open', side_effect=fake_open):
            samples = self.publisher._collect_xe_rapl_power(labels)

        self.assertEqual(len(samples), 1)
        self.assertEqual(samples[0]['name'], 'reefy_gpu_power_watts')
        self.assertEqual(samples[0]['labels']['power_source'], 'rapl_uncore')
        self.assertAlmostEqual(samples[0]['value'], 1.5)

    def test_collect_power_emits_all_rapl_domains(self):
        self.publisher._prev_power_energy = {
            '/sys/class/powercap/intel-rapl:0/energy_uj': (1000000.0, 10.0),
            '/sys/class/powercap/intel-rapl:0:0/energy_uj': (2000000.0, 10.0),
            '/sys/class/powercap/intel-rapl:0:1/energy_uj': (3000000.0, 10.0),
        }

        def fake_listdir(path):
            if path == '/sys/class/powercap':
                return ['intel-rapl:0', 'intel-rapl:0:0', 'intel-rapl:0:1']
            return []

        def fake_open(path, *args, **kwargs):
            if path.endswith('/intel-rapl:0/name'):
                return StringIO('package-0\n')
            if path.endswith('/intel-rapl:0:0/name'):
                return StringIO('core\n')
            if path.endswith('/intel-rapl:0:1/name'):
                return StringIO('uncore\n')
            raise OSError(path)

        def fake_read_float(path):
            if path.endswith('/intel-rapl:0/energy_uj'):
                return 21000000.0
            if path.endswith('/intel-rapl:0:0/energy_uj'):
                return 12000000.0
            if path.endswith('/intel-rapl:0:1/energy_uj'):
                return 8000000.0
            return None

        with mock.patch.object(self.publisher.time, 'time',
                               return_value=20.0), \
             mock.patch.object(self.publisher.os.path, 'isdir',
                               return_value=True), \
             mock.patch.object(self.publisher.os, 'listdir',
                               side_effect=fake_listdir), \
             mock.patch.object(self.publisher, '_read_float',
                               side_effect=fake_read_float), \
             mock.patch('builtins.open', side_effect=fake_open):
            samples = self.publisher.collect_power()

        self.assertEqual([s['name'] for s in samples],
                         ['reefy_power_watts'] * 3)
        by_domain = {s['labels']['domain']: s for s in samples}
        self.assertEqual(by_domain['intel-rapl:0']['labels']['name'],
                         'package-0')
        self.assertEqual(by_domain['intel-rapl:0:0']['labels']['name'],
                         'core')
        self.assertEqual(by_domain['intel-rapl:0:1']['labels']['name'],
                         'uncore')
        self.assertAlmostEqual(by_domain['intel-rapl:0']['value'], 2.0)
        self.assertAlmostEqual(by_domain['intel-rapl:0:0']['value'], 1.0)
        self.assertAlmostEqual(by_domain['intel-rapl:0:1']['value'], 0.5)

    def test_collect_power_handles_energy_counter_wrap(self):
        self.publisher._prev_power_energy = {
            '/sys/class/powercap/intel-rapl:0/energy_uj': (950.0, 10.0),
        }

        def fake_listdir(path):
            if path == '/sys/class/powercap':
                return ['intel-rapl:0']
            return []

        def fake_open(path, *args, **kwargs):
            if path.endswith('/name'):
                return StringIO('package-0\n')
            raise OSError(path)

        def fake_read_float(path):
            if path.endswith('/energy_uj'):
                return 50.0
            if path.endswith('/max_energy_range_uj'):
                return 1000.0
            return None

        with mock.patch.object(self.publisher.time, 'time',
                               return_value=20.0), \
             mock.patch.object(self.publisher.os.path, 'isdir',
                               return_value=True), \
             mock.patch.object(self.publisher.os, 'listdir',
                               side_effect=fake_listdir), \
             mock.patch.object(self.publisher, '_read_float',
                               side_effect=fake_read_float), \
             mock.patch('builtins.open', side_effect=fake_open):
            samples = self.publisher.collect_power()

        self.assertEqual(len(samples), 1)
        self.assertEqual(samples[0]['labels']['source'], 'rapl')
        self.assertAlmostEqual(samples[0]['value'], 0.00001)

    def test_thermal_zone_fallback_prefers_tcpu_pci(self):
        def fake_listdir(path):
            if path == '/sys/class/thermal':
                return ['thermal_zone0', 'thermal_zone1', 'thermal_zone2']
            return []

        def fake_open(path, *args, **kwargs):
            if path.endswith('/thermal_zone0/type'):
                return StringIO('x86_pkg_temp\n')
            if path.endswith('/thermal_zone1/type'):
                return StringIO('TCPU_PCI\n')
            if path.endswith('/thermal_zone2/type'):
                return StringIO('acpitz\n')
            raise OSError(path)

        def fake_read_float(path):
            if path.endswith('/thermal_zone0/temp'):
                return 66000.0
            if path.endswith('/thermal_zone1/temp'):
                return 65000.0
            return None

        labels = {'gpu': '0', 'name': 'Intel GPU', 'driver': 'xe'}
        with mock.patch.object(self.publisher.os.path, 'isdir',
                               return_value=True), \
             mock.patch.object(self.publisher.os, 'listdir',
                               side_effect=fake_listdir), \
             mock.patch.object(self.publisher, '_read_float',
                               side_effect=fake_read_float), \
             mock.patch('builtins.open', side_effect=fake_open):
            samples = self.publisher._collect_xe_thermal_zone_temp(labels)

        self.assertEqual(samples, [{
            'name': 'reefy_gpu_temp_celsius',
            'labels': {
                'gpu': '0',
                'name': 'Intel GPU',
                'driver': 'xe',
                'temp_source': 'thermal_zone:TCPU_PCI',
            },
            'value': 65.0,
        }])


class MixedGpuIndexTests(unittest.TestCase):
    def setUp(self):
        self.publisher = _load_publisher()

    def test_next_gpu_index_continues_after_nvidia_samples(self):
        samples = [
            {'name': 'reefy_gpu_util_pct', 'labels': {'gpu': '0'}},
            {'name': 'reefy_gpu_power_watts', 'labels': {'gpu': '2'}},
            {'name': 'reefy_cpu_pct', 'value': 50},
        ]
        self.assertEqual(self.publisher._next_gpu_index(samples), 3)


if __name__ == '__main__':
    unittest.main()
