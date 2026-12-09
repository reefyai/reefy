"""Regression tests for reefy.control.

Most tests inspect source via find_spec. Behavior tests load the module
with a minimal paho stub so they also run in the paho-less test image."""

import ast
import importlib.util
import json
import tempfile
from pathlib import Path
import sys
import types
import unittest
from unittest import mock

import _bootstrap  # noqa: F401  (puts the reefy package on sys.path)
from reefy import compatibility


def _control_src():
    spec = importlib.util.find_spec('reefy.control')
    with open(spec.origin) as f:
        return f.read()


def _load_control_module():
    """Load reefy.control without requiring paho in the unit-test image."""
    source_spec = importlib.util.find_spec('reefy.control')
    module_spec = importlib.util.spec_from_file_location(
        'reefy_control_behavior_test', source_spec.origin)
    module = importlib.util.module_from_spec(module_spec)

    paho = types.ModuleType('paho')
    paho.__path__ = []
    paho_mqtt = types.ModuleType('paho.mqtt')
    paho_mqtt.__path__ = []
    paho_client = types.ModuleType('paho.mqtt.client')
    paho.mqtt = paho_mqtt
    paho_mqtt.client = paho_client

    modules = {
        module_spec.name: module,
        'paho': paho,
        'paho.mqtt': paho_mqtt,
        'paho.mqtt.client': paho_client,
    }
    with mock.patch.dict(sys.modules, modules):
        module_spec.loader.exec_module(module)
    return module


class IdentityHandoffTests(unittest.TestCase):
    restart = mock.call([
        'systemctl', '--no-block', 'restart', 'reefy-control.service',
        'reefy-log-publisher.service', 'reefy-metrics-publisher.service',
    ], check=True)

    def test_provision_restarts_publishers_after_saving_adopted_identity(self):
        control = _load_control_module()
        plane = object.__new__(control.ControlPlane)
        plane.client = mock.Mock()
        plane._storage = mock.Mock()
        plane.topic_prefix = 'reefy/synthetic-owner'
        plane.bootstrap_uuid = 'synthetic-bootstrap'
        plane.hostname = 'synthetic-host'
        opened = mock.mock_open()
        sequence = mock.Mock()
        sequence.attach_mock(opened, 'open')
        sequence.attach_mock(plane.client.disconnect, 'disconnect')
        sequence.attach_mock(mock.Mock(), 'run')
        with mock.patch.object(control, 'open', opened, create=True), \
                mock.patch.object(control.os.path, 'exists', return_value=False), \
                mock.patch.object(control.os.path, 'isdir', return_value=False), \
                mock.patch.object(control.os, 'chmod'), \
                mock.patch.object(control.time, 'sleep'), \
                mock.patch.object(control.subprocess, 'run', sequence.run):
            self.assertEqual(
                plane._do_provision({}, 'synthetic-device', 'synthetic-cert', mock.Mock()),
                'Provisioned')
        sequence.assert_has_calls([
            mock.call.open('/mnt/reefy-data/state/device-uuid', 'w'),
            mock.call.open().write('synthetic-device'),
            mock.call.open('/mnt/reefy-data/state/device.crt', 'w'),
            mock.call.open().write('synthetic-cert'),
            mock.call.disconnect(),
            mock.call.run(*self.restart.args, **self.restart.kwargs),
        ], any_order=True)
        self.assertLess(sequence.mock_calls.index(mock.call.open().write('synthetic-cert')),
                        sequence.mock_calls.index(mock.call.disconnect()))
        self.assertEqual(sequence.mock_calls[-1],
                         mock.call.run(*self.restart.args, **self.restart.kwargs))

    def test_identity_reset_removes_pq_keys_but_preserves_apps_and_storage(self):
        control = _load_control_module()
        from reefy import identity_migration
        migration_lock = identity_migration.migration_lock
        plane = object.__new__(control.ControlPlane)
        plane.client = mock.Mock()
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            identity = state / 'identity/synthetic-generation'
            identity.mkdir(parents=True)
            (identity / 'pq.key').write_text('synthetic-private-key')
            (state / 'identity/active').write_text('synthetic-generation')
            for filename in ('device-uuid', 'device.crt', 'device.key'):
                (state / filename).write_text('synthetic-old-identity')
            for filename in ('app-data', 'storage-key'):
                (state / filename).write_text('synthetic-preserved')
            join = control.os.path.join
            rmtree = control.shutil.rmtree
            def local_join(base, *parts):
                return join(str(state) if base == '/mnt/reefy-data/state' else base, *parts)
            def local_remove(path, **kwargs):
                if str(path).startswith(str(state) + '/'):
                    return rmtree(path, **kwargs)
                self.assertEqual(path, '/var/lib/tailscale')
            with mock.patch.object(control.os.path, 'join', side_effect=local_join), \
                    mock.patch.object(control.shutil, 'rmtree', side_effect=local_remove), \
                    mock.patch.object(identity_migration, 'migration_lock', side_effect=lambda path: migration_lock(state)), \
                    mock.patch.object(control.subprocess, 'run') as run:
                plane._reset_identity()
            self.assertEqual(run.call_args, self.restart)
            plane.client.disconnect.assert_called_once_with()
            self.assertFalse((state / 'identity').exists())
            for filename in ('device-uuid', 'device.crt', 'device.key'):
                self.assertFalse((state / filename).exists())
            for filename in ('app-data', 'storage-key'):
                self.assertEqual((state / filename).read_text(), 'synthetic-preserved')


class StorageRecoveryFailureTests(unittest.TestCase):
    def test_provisioning_refusal_precedes_storage_and_identity_changes(self):
        control = _load_control_module()
        plane = object.__new__(control.ControlPlane)
        plane.client = mock.Mock()
        plane.topic_prefix = 'reefy/synthetic-public'
        plane._storage = mock.Mock()
        with mock.patch.object(control.os.path, 'exists', return_value=True), \
                mock.patch.object(control.subprocess, 'run') as run, \
                mock.patch('builtins.open') as opened:
            with self.assertRaisesRegex(RuntimeError, 'repair storage before provisioning'):
                plane._handle_provision({
                    'uuid': 'synthetic-device', 'device_cert': 'synthetic-certificate',
                    'storage_config': {'devices': ['nvme0n1'], 'agree_destroy': True},
                })
        plane._storage._ensure_persistent_storage.assert_not_called()
        run.assert_not_called()
        opened.assert_not_called()
        stage = json.loads(plane.client.publish.call_args.args[1])
        self.assertEqual(stage['stage'], 'error')

    def test_bootstrap_registration_survives_storage_failure(self):
        control = _load_control_module()
        plane = object.__new__(control.ControlPlane)
        plane.mode = 'bootstrap'
        plane.hostname = 'synthetic-host'
        plane.broker = 'broker.example.invalid'
        plane.port = 8883
        plane._compatibility = None
        plane._get_status_topic = mock.Mock(return_value='synthetic/status')
        plane._handle_bootstrap_connect = mock.Mock()
        client = mock.Mock()
        with mock.patch.object(control.os.path, 'exists', return_value=True):
            plane.on_connect(client, None, None, 0)
        plane._handle_bootstrap_connect.assert_called_once_with(client)
        status = json.loads(client.publish.call_args.args[1])
        self.assertEqual(status['status'], 'online')
        self.assertIn('MQTT terminal remains available', status['message'])


class ConnectionOwnershipTests(unittest.TestCase):
    def test_network_loop_is_the_only_reconnect_owner(self):
        control = _load_control_module()
        instance = object.__new__(control.ControlPlane)
        instance.client = mock.Mock()
        instance._run_network_loop = mock.Mock(side_effect=KeyboardInterrupt)
        instance.ca_cert = 'synthetic-ca'
        instance.client_cert = 'synthetic-cert'
        instance.client_key = 'synthetic-key'
        instance.transport = 'tcp'
        instance.broker = 'broker.example.invalid'
        instance.port = 8883
        instance._start_connection_watchdog = mock.Mock()
        instance._start_tailscale_monitor = mock.Mock()
        instance._start_control_varlink = mock.Mock()
        with mock.patch.object(control.threading, 'Thread') as thread, \
                mock.patch('reefy.mqtt_tls.ssl.SSLContext'), \
                mock.patch.object(control.subprocess, 'Popen') as process:
            with self.assertRaises(KeyboardInterrupt):
                instance.run()
        instance.client.connect.assert_called_once_with(
            'broker.example.invalid', 8883, keepalive=30)
        instance._run_network_loop.assert_called_once_with(instance.client)
        instance.client.loop_forever.assert_not_called()
        instance.client.reconnect.assert_not_called()
        thread.assert_not_called()
        process.assert_not_called()
        instance._start_connection_watchdog.assert_called_once()
        instance._start_tailscale_monitor.assert_called_once()
        instance._start_control_varlink.assert_called_once()


class CompatibilityManifestTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.control = _load_control_module()

    def test_image_manifest_is_valid_and_commands_are_implemented(self):
        manifest_path = (
            Path(__file__).resolve().parents[1]
            / 'rootfs-overlay/usr/share/reefy/compatibility.json')
        manifest = compatibility.load_manifest(str(manifest_path))

        self.assertEqual(manifest['manifest_version'], 1)
        self.assertEqual(
            manifest['protocols']['desired_state']['features']
            ['app_run_state'], 1)
        self.assertEqual(
            manifest['protocols']['events']['instance_health'], 2)
        self.assertEqual(
            manifest['protocols']['commands']['restart_instance'], 2)
        self.assertTrue(
            set(manifest['protocols']['commands'])
            <= set(self.control.ControlPlane.COMMAND_HANDLERS))

    def test_crypto_profiles_extend_the_existing_manifest_without_new_commands(self):
        manifest = {'manifest_version': 1, 'protocols': {
            'crypto': {'profiles': ['mldsa65-mtls-v1', 'future-profile-v2'], 'future': True},
            'future_family': {'kept': True}}}
        self.assertIs(compatibility.validate_manifest(manifest), manifest)
        self.assertEqual(compatibility.crypto_profiles(manifest), ['mldsa65-mtls-v1', 'future-profile-v2'])
        self.assertEqual(compatibility.boot_policy_files(manifest),
                         {'etc/reefy-mtls-policy': b'mldsa65-mtls-v1\n'})
        self.assertEqual(compatibility.crypto_profiles({'manifest_version': 1, 'protocols': {}}), [])
        self.assertEqual(compatibility.boot_policy_files({'manifest_version': 1, 'protocols': {}}), {})
        for crypto in (None, [], {}, {'profiles': None}, {'profiles': 'mldsa65-mtls-v1'},
                       {'profiles': [True]}, {'profiles': [{}]}, {'profiles': ['mldsa65-mtls-v1']*2},
                       {'profiles': ['Invalid-v1']}, {'profiles': ['profile-v0']},
                       {'profiles': ['a'*127+'-v1']},
                       {'profiles': ['profile-'+str(i)+'-v1' for i in range(33)]}):
            with self.subTest(crypto=crypto), self.assertRaises(ValueError):
                compatibility.validate_manifest({'manifest_version': 1, 'protocols': {'crypto': crypto}})

    def test_warm_target_retires_only_the_owned_legacy_capability_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); directory = root/'usr/share/reefy'; directory.mkdir(parents=True)
            manifest = directory/'compatibility.json'
            value = b'{"manifest_version":1,"protocols":{"crypto":{"profiles":["mldsa65-mtls-v1"]}}}'
            manifest.write_bytes(value)
            legacy = directory/'crypto-profiles.json'; legacy.write_bytes(b'old declaration')
            unrelated = directory/'unrelated'; unrelated.write_bytes(b'preserved')
            compatibility.finalize_image_manifest(root)
            self.assertFalse(legacy.exists())
            self.assertEqual(manifest.read_bytes(), value)
            self.assertEqual(unrelated.read_bytes(), b'preserved')
            legacy.write_bytes(b'old declaration')
            manifest.write_text('{"manifest_version":1,"protocols":{"crypto":null}}')
            with self.assertRaises(ValueError): compatibility.finalize_image_manifest(root)
            self.assertEqual(legacy.read_bytes(), b'old declaration')

    def test_invalid_image_manifest_is_reported_not_downgraded_to_absent(self):
        with mock.patch.object(
                self.control, 'load_manifest',
                side_effect=ValueError('synthetic invalid manifest')):
            self.assertEqual(
                self.control.ControlPlane._load_compatibility(), {})

        with mock.patch.object(
                self.control, 'load_manifest',
                side_effect=FileNotFoundError()):
            self.assertIsNone(
                self.control.ControlPlane._load_compatibility())

    def test_online_status_contains_the_immutable_snapshot(self):
        plane = self.control.ControlPlane()
        plane.mode = 'device'
        plane.topic_prefix = 'reefy/synthetic-public'
        plane.device_uuid = 'synthetic-device'
        plane.client = mock.Mock()
        plane._compatibility = {
            'manifest_version': 1,
            'protocols': {},
        }

        with mock.patch.object(plane, '_get_hw_info', return_value={}), \
                mock.patch.object(
                    plane, '_read_device_password', return_value=None):
            plane._publish_status('online', 'Synthetic connection')

        payload = json.loads(plane.client.publish.call_args.args[1])
        self.assertEqual(payload['compatibility'], plane._compatibility)


class CommandIdempotencyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.control = _load_control_module()

    def _plane(self):
        plane = self.control.ControlPlane()
        plane.mode = 'device'
        plane.topic_prefix = 'reefy/synthetic-public'
        plane.current_uuid = 'synthetic-device'
        plane.client = mock.Mock()
        return plane

    def test_duplicate_running_command_is_not_dispatched_twice(self):
        plane = self._plane()
        thread = mock.Mock()
        with mock.patch.object(
                self.control.threading, 'Thread', return_value=thread) as ctor:
            plane._handle_command({'action': 'reboot', 'id': 'cmd-synthetic'})
            plane._handle_command({'action': 'reboot', 'id': 'cmd-synthetic'})

        ctor.assert_called_once()
        thread.start.assert_called_once()
        replay = json.loads(plane.client.publish.call_args.args[1])
        self.assertEqual(replay, {
            'id': 'cmd-synthetic', 'status': 'running'})

    def test_completed_command_response_is_replayed_exactly(self):
        plane = self._plane()
        self.assertIsNone(plane._claim_command('cmd-synthetic'))
        plane._send_command_response(
            'cmd-synthetic', status='success', message='Synthetic success')
        plane.client.reset_mock()

        with mock.patch.object(self.control.threading, 'Thread') as ctor:
            plane._handle_command({'action': 'reboot', 'id': 'cmd-synthetic'})

        ctor.assert_not_called()
        replay = json.loads(plane.client.publish.call_args.args[1])
        self.assertEqual(replay, {
            'id': 'cmd-synthetic',
            'status': 'success',
            'message': 'Synthetic success',
        })


class BootApplyRegressionTests(unittest.TestCase):
    def test_no_control_side_offline_boot_apply(self):
        # The data plane owns boot reconcile (reefy.dataplane._boot_apply).
        # A control-side offline apply at boot delegated over Varlink to a
        # socket that wasn't up yet ("data plane unreachable") and held the
        # apply lock so the legit on-connect apply got skipped. It must
        # stay gone - control's boot job is to call home.
        src = _control_src()
        self.assertNotIn('Applying saved desired state (offline)', src)
        self.assertNotIn('skipping offline apply', src)


class StateOwnershipRegressionTests(unittest.TestCase):
    def test_control_never_writes_desired_state(self):
        # The data plane is the SOLE writer of desired-state.json: it reads
        # the prior file as old_state for diff-based cleanup (LV reclaim,
        # static-IP removal) before overwriting. Control writing the file
        # first clobbered that read (old_state == new_state -> reclaim a
        # no-op, the e2e backup-lvm failure). Control must only forward
        # state over Varlink, never persist it.
        src = _control_src()
        self.assertNotIn("DESIRED_STATE_PATH, 'w'", src)
        self.assertNotIn('Saved desired state', src)

    def test_control_resyncs_via_reconcile(self):
        # On connect, control asks the data plane to re-apply its own saved
        # state via the Reconcile Varlink call, rather than reading
        # desired-state.json and forwarding it.
        tree = ast.parse(_control_src())
        handler = next(node for node in ast.walk(tree)
                       if isinstance(node, ast.FunctionDef)
                       and node.name == '_handle_device_connect')
        calls = [node for node in ast.walk(handler)
                 if isinstance(node, ast.Call)
                 and isinstance(node.func, ast.Attribute)
                 and node.func.attr == '_submit_and_wait_apply']
        self.assertEqual([node.args[0].value for node in calls], ['SubmitReconcile'])


class HardwareInventoryRegressionTests(unittest.TestCase):
    def test_lsblk_collects_all_columns_without_changing_size_format(self):
        # Full disk topology is needed to diagnose model, transport, and
        # logical-sector incompatibilities from stored hw_info. Keep sizes
        # human-readable because existing API consumers display them as-is.
        src = _control_src()
        self.assertIn("('lsblk', ['lsblk', '-J', '-O'])", src)
        self.assertNotIn("['lsblk', '-J', '-b', '-O']", src)


class VarlinkStartupRaceTests(unittest.TestCase):
    def test_varlink_call_waits_out_reconciler_startup(self):
        # reefy-control and reefy-reconciler start in parallel; control
        # connects to MQTT and fires reconcile-on-connect a few seconds
        # before the reconciler binds /run/reefy/reconciler.sock. The old
        # _varlink_call burned its short retry budget (3x2s) before the
        # socket existed and logged a spurious "data plane unreachable:
        # [Errno 2] No such file or directory" on every boot. The fix
        # treats "socket not ready yet" (ENOENT / connection refused) as a
        # transient startup condition and keeps retrying for a grace
        # window that outlasts the reconciler's startup. Source-level
        # (control imports paho at module top, so it can't be executed
        # here) - guards the grace + not-ready detection from regressing.
        src = _control_src()
        self.assertIn('startup_grace_s', src)
        self.assertIn('FileNotFoundError', src)
        self.assertIn('not_ready', src)


class DesiredStateErrorPropagationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.control = _load_control_module()

    def _plane(self):
        plane = self.control.ControlPlane()
        plane.mode = 'device'
        plane.topic_prefix = 'reefy/synthetic-public'
        return plane

    def test_apply_command_submits_and_waits_for_its_request(self):
        plane = self._plane()
        calls = []

        def varlink(method, **kwargs):
            calls.append((method, kwargs))
            if method == 'SubmitApply':
                return {'ok': True, 'request_id': 'synthetic-request'}
            return {
                'found': True,
                'request_id': 'synthetic-request',
                'status': 'succeeded',
                'error': '',
                'warnings': [],
                'applied': True,
            }

        with mock.patch.object(plane, '_varlink_call', side_effect=varlink), \
                mock.patch.object(plane, '_publish_stage'), \
                mock.patch.object(plane, '_publish_status'), \
                mock.patch.object(plane, '_publish_state_hash'), \
                mock.patch.object(
                    self.control.shared, 'wait_for_tunnel_health'), \
                mock.patch.object(self.control, 'log'):
            result = plane._apply_state_command(
                {'state': {'sequence': 'active'}})

        self.assertEqual(result, 'State applied')
        self.assertEqual(calls[0][0], 'SubmitApply')
        self.assertEqual(calls[1], (
            'WaitApply', {'request_id': 'synthetic-request'}))

    def test_apply_failure_publishes_exact_error_and_command_fails(self):
        error = (
            'No safe common LUKS sector size for selected devices '
            'required=4096: /dev/sdb logical=512 physical=512')
        plane = self._plane()
        payload = {
            'action': 'apply_state',
            'state': {'storage': {'devices': ['sda', 'sdb']}},
        }

        def varlink(method, **kwargs):
            if method == 'SubmitApply':
                return {'ok': True, 'request_id': 'synthetic-failed'}
            return {
                'found': True,
                'request_id': 'synthetic-failed',
                'status': 'failed',
                'error': error,
                'warnings': [],
                'applied': True,
            }

        with mock.patch.object(
                plane, '_varlink_call', side_effect=varlink), \
                mock.patch.object(plane, '_publish_stage') as stage, \
                mock.patch.object(plane, '_publish_status') as status, \
                mock.patch.object(plane, '_publish_state_hash') as state_hash, \
                mock.patch.object(plane, '_send_command_response') as response, \
                mock.patch.object(
                    self.control.shared, 'wait_for_tunnel_health') as wait, \
                mock.patch.object(self.control, 'log'):
            plane._run_command('_apply_state_command', payload, 'cmd-1')

        self.assertEqual(stage.call_args_list, [
            mock.call('applying', 'Applying desired state'),
            mock.call('error', error),
        ])
        response.assert_called_once_with(
            'cmd-1', status='error', error=error)
        status.assert_not_called()
        state_hash.assert_not_called()
        wait.assert_not_called()

    def test_reconcile_failure_stays_online_and_publishes_exact_error(self):
        error = 'Selected storage device(s) not found: /dev/sdb'
        plane = self._plane()

        def varlink(method, **kwargs):
            if method == 'SubmitReconcile':
                return {'ok': True, 'request_id': 'synthetic-reconcile'}
            return {
                'found': True,
                'request_id': 'synthetic-reconcile',
                'status': 'failed',
                'error': error,
                'warnings': [],
                'applied': True,
            }

        with mock.patch.object(
                plane, '_varlink_call', side_effect=varlink), \
                mock.patch.object(plane, '_publish_stage') as stage, \
                mock.patch.object(plane, '_publish_status') as status, \
                mock.patch.object(plane, '_publish_state_hash') as state_hash, \
                mock.patch.object(
                    self.control.shared, 'wait_for_tunnel_health') as wait, \
                mock.patch.object(self.control, 'log'):
            plane._handle_device_connect(mock.sentinel.client)

        status.assert_called_once_with('online', 'Device connected')
        stage.assert_called_once_with('error', error)
        state_hash.assert_not_called()
        wait.assert_not_called()

    def test_successful_apply_publishes_ready_with_storage_warning(self):
        plane = self._plane()
        warnings = [
            {'code': 'storage.cap_not_enforced', 'message': 'Storage cap could not be enforced', 'subject': {'kind': 'volume', 'id': 'synthetic-one/media'}},
            {'code': 'storage.cap_not_enforced', 'message': 'Storage cap could not be enforced', 'subject': {'kind': 'volume', 'id': 'synthetic-two/cache'}},
        ]

        def varlink(method, **kwargs):
            if method == 'SubmitApply':
                return {'ok': True, 'request_id': 'synthetic-warning'}
            return {
                'found': True,
                'request_id': 'synthetic-warning',
                'status': 'succeeded_with_warnings',
                'error': '',
                'warnings': warnings,
                'applied': True,
            }

        with mock.patch.object(
                plane, '_varlink_call', side_effect=varlink), \
                mock.patch.object(plane, '_publish_stage') as stage, \
                mock.patch.object(plane, '_publish_status'), \
                mock.patch.object(plane, '_publish_state_hash'), \
                mock.patch.object(
                    self.control.shared, 'wait_for_tunnel_health'), \
                mock.patch.object(self.control, 'log'):
            plane._apply_and_publish(state={'synthetic': True})

        self.assertEqual(stage.call_args_list, [
            mock.call('applying', 'Applying desired state'),
            mock.call(
                'ready',
                'Device ready with warnings: volume synthetic-one/media: '
                'Storage cap could not be enforced; volume synthetic-two/cache: '
                'Storage cap could not be enforced'),
        ])

    def test_reconcile_publishes_ready_with_storage_warning(self):
        plane = self._plane()
        warning = {'code': 'storage.cap_not_enforced', 'message': 'Storage cap could not be enforced', 'subject': {'kind': 'volume', 'id': 'synthetic-app/media'}}

        def varlink(method, **kwargs):
            if method == 'SubmitReconcile':
                return {'ok': True, 'request_id': 'synthetic-reconcile'}
            return {
                'found': True,
                'request_id': 'synthetic-reconcile',
                'status': 'succeeded_with_warnings',
                'error': '',
                'warnings': [warning],
                'applied': True,
            }

        with mock.patch.object(
                plane, '_varlink_call', side_effect=varlink), \
                mock.patch.object(plane, '_publish_stage') as stage, \
                mock.patch.object(plane, '_publish_status'), \
                mock.patch.object(plane, '_publish_state_hash'), \
                mock.patch.object(
                    self.control.shared, 'wait_for_tunnel_health'), \
                mock.patch.object(self.control, 'log'):
            plane._handle_device_connect(mock.sentinel.client)

        stage.assert_called_once_with(
            'ready',
            'Device ready with warnings: volume synthetic-app/media: '
            'Storage cap could not be enforced')

    def test_empty_warnings_keep_plain_ready_message(self):
        plane = self._plane()
        self.assertEqual(plane._ready_stage_message([]), 'Device ready')

    def test_older_completion_cannot_overwrite_newer_applying_stage(self):
        plane = self._plane()
        plane._latest_apply_request_id = 'newer-request'
        older = {
            'found': True,
            'request_id': 'older-request',
            'status': 'succeeded',
            'error': '',
            'warnings': [],
            'applied': True,
        }
        with mock.patch.object(
                plane, '_apply_desired_state', return_value=older), \
                mock.patch.object(plane, '_publish_stage') as stage, \
                mock.patch.object(plane, '_publish_status') as status, \
                mock.patch.object(plane, '_publish_state_hash') as state_hash, \
                mock.patch.object(
                    self.control.shared, 'wait_for_tunnel_health') as wait, \
                mock.patch.object(self.control, 'log'):
            plane._apply_and_publish(state={'synthetic': True})

        stage.assert_called_once_with('applying', 'Applying desired state')
        status.assert_not_called()
        state_hash.assert_not_called()
        wait.assert_not_called()

    def test_stage_and_command_error_payloads_are_redacted(self):
        secret = 'synthetic-control-boundary-secret'
        plane = self._plane()
        plane.device_uuid = 'synthetic-device'
        plane.current_uuid = 'synthetic-device'
        plane.client = mock.Mock()

        plane._publish_stage('error', f'client_secret={secret}')
        stage_payload = json.loads(plane.client.publish.call_args.args[1])
        self.assertNotIn(secret, stage_payload['message'])
        self.assertIn('[REDACTED]', stage_payload['message'])

        plane.client.reset_mock()
        plane._send_command_response(
            'synthetic-command', status='error', error=f'token={secret}')
        response_payload = json.loads(plane.client.publish.call_args.args[1])
        self.assertNotIn(secret, response_payload['error'])
        self.assertIn('[REDACTED]', response_payload['error'])

        plane.client.reset_mock()
        plane._send_command_response(
            'synthetic-command', message=f'credentials=["{secret}"]')
        response_payload = json.loads(plane.client.publish.call_args.args[1])
        self.assertNotIn(secret, response_payload['message'])
        self.assertIn('[REDACTED]', response_payload['message'])

    def test_control_varlink_error_is_redacted(self):
        secret = 'synthetic-sidecar-secret'
        plane = self._plane()
        plane.device_uuid = 'synthetic-device'
        plane.client = mock.Mock()
        plane.client.is_connected.return_value = True
        plane.client.publish.side_effect = RuntimeError(f'api_key={secret}')

        result = plane._ctl_publish_event('notify', '{}')

        self.assertFalse(result['ok'])
        self.assertNotIn(secret, result['error'])
        self.assertIn('[REDACTED]', result['error'])


class SensitiveDownloadLoggingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.control = _load_control_module()

    def _plane(self):
        plane = self.control.ControlPlane()
        plane.mode = 'device'
        return plane

    def test_bootstrap_failure_does_not_log_url_or_command_headers(self):
        secret = 'synthetic-bootstrap-signature'
        header_secret = 'synthetic-bootstrap-device'
        url = f'https://download.invalid/bundle?signature={secret}'
        failure = self.control.subprocess.CalledProcessError(
            22, ['curl', '-H', f'X-Device-UUID: {header_secret}', url])
        messages = []
        with mock.patch.object(
                self.control.subprocess, 'run', side_effect=failure), \
                mock.patch.object(
                    self.control, 'log',
                    side_effect=lambda source, message: messages.append(message)):
            self._plane()._download_and_run_bootstrap(url, header_secret)

        rendered = '\n'.join(messages)
        self.assertNotIn(secret, rendered)
        self.assertNotIn(header_secret, rendered)
        self.assertIn('Bootstrap command failed (exit 22)', rendered)

    def test_firmware_download_failure_does_not_log_url_or_stderr(self):
        secret = 'synthetic-firmware-signature'
        url = f'https://download.invalid/image?signature={secret}'
        result = types.SimpleNamespace(
            returncode=22, stdout='', stderr=f'failed URL {url}')
        messages = []
        plane = self._plane()
        with mock.patch.object(
                self.control.subprocess, 'run', return_value=result), \
                mock.patch.object(self.control.os.path, 'exists', return_value=False), \
                mock.patch.object(self.control.os, 'makedirs'), \
                mock.patch.object(plane, '_publish_stage') as stage, \
                mock.patch.object(
                    self.control, 'log',
                    side_effect=lambda source, message: messages.append(message)):
            plane._update_firmware({
                'url': url,
                'version': 'synthetic-version',
            })

        rendered = '\n'.join(
            messages + [str(call) for call in stage.call_args_list])
        self.assertNotIn(secret, rendered)
        self.assertIn('Firmware download failed (curl exit 22)', rendered)

    def test_reflash_download_failure_does_not_log_url_or_stderr(self):
        secret = 'synthetic-reflash-signature'
        url = f'https://download.invalid/reflash?signature={secret}'
        result = types.SimpleNamespace(
            returncode=22, stdout='', stderr=f'failed URL {url}')
        messages = []
        plane = self._plane()
        plane._storage._find_usb_disk = mock.Mock(
            return_value='/dev/synthetic-disk')
        plane._storage._find_data_dir = mock.Mock(
            return_value='/mnt/reefy-data')
        with mock.patch.object(
                self.control.subprocess, 'run', return_value=result), \
                mock.patch.object(
                    self.control.os, 'statvfs',
                    return_value=types.SimpleNamespace(
                        f_bavail=10_000, f_frsize=4096)), \
                mock.patch.object(plane, '_publish_stage') as stage, \
                mock.patch.object(
                    self.control, 'log',
                    side_effect=lambda source, message: messages.append(message)):
            plane._reset_to_bootstrap({
                'reflash': True,
                'image_url': url,
                'size': 0,
            })

        rendered = '\n'.join(
            messages + [str(call) for call in stage.call_args_list])
        self.assertNotIn(secret, rendered)
        self.assertIn('Reflash download failed (curl exit 22)', rendered)

    def test_customer_bundle_failure_does_not_publish_url_or_header(self):
        secret = 'synthetic-config-signature'
        header_secret = 'synthetic-config-device'
        url = f'https://download.invalid/config?signature={secret}'
        failure = self.control.subprocess.CalledProcessError(
            22, ['curl', '-H', f'X-Device-UUID: {header_secret}', url])
        messages = []
        plane = self._plane()
        plane.device_uuid = header_secret
        with mock.patch.object(
                self.control.subprocess, 'run', side_effect=failure), \
                mock.patch.object(self.control.os, 'makedirs'), \
                mock.patch.object(plane, '_publish_status') as status, \
                mock.patch.object(
                    self.control, 'log',
                    side_effect=lambda source, message: messages.append(message)):
            plane._apply_config({
                'bundle_url': url,
                'version': 'synthetic-version',
            })

        rendered = '\n'.join(
            messages + [str(call) for call in status.call_args_list])
        self.assertNotIn(secret, rendered)
        self.assertNotIn(header_secret, rendered)
        self.assertIn('Configuration command failed (exit 22)', rendered)


class SensitivePasswordRotationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.control = _load_control_module()

    def _run_rotation(self, subprocess_side_effect):
        plane = self.control.ControlPlane()
        plane.mode = 'device'
        responses = mock.Mock()
        messages = []
        with mock.patch.object(
                self.control.os, 'urandom', return_value=bytes(12)), \
                mock.patch.object(self.control.os, 'makedirs'), \
                mock.patch.object(self.control.os, 'chmod'), \
                mock.patch('builtins.open', mock.mock_open()), \
                mock.patch.object(
                    self.control.subprocess, 'run',
                    side_effect=subprocess_side_effect), \
                mock.patch.object(
                    plane, '_send_command_response', responses), \
                mock.patch.object(
                    self.control, 'log',
                    side_effect=lambda source, message: messages.append(message)):
            plane._run_command('_rotate_device_password', {}, 'synthetic-command')
        return responses, '\n'.join(messages)

    def test_password_hash_timeout_does_not_surface_password_argv(self):
        password = 'a' * 12
        failure = self.control.subprocess.TimeoutExpired(
            ['mkpasswd', password], 5)

        responses, messages = self._run_rotation(failure)

        rendered = messages + str(responses.call_args_list)
        self.assertNotIn(password, rendered)
        self.assertIn('Password rotation command failed', rendered)

    def test_shadow_update_timeout_does_not_surface_password_hash_argv(self):
        password = 'a' * 12
        password_hash = 'synthetic-shadow-hash'

        def run(command, **kwargs):
            if command[0] == 'mkpasswd':
                return types.SimpleNamespace(
                    returncode=0, stdout=password_hash + '\n', stderr='')
            raise self.control.subprocess.TimeoutExpired(command, 5)

        responses, messages = self._run_rotation(run)

        rendered = messages + str(responses.call_args_list)
        self.assertNotIn(password, rendered)
        self.assertNotIn(password_hash, rendered)
        self.assertIn('Password rotation command failed', rendered)

    def test_raw_tracebacks_are_not_written_to_device_logs(self):
        self.assertNotIn('traceback.print_exc()', _control_src())





class ControlPublishEventTests(unittest.TestCase):
    """The sidecar publish path (io.reefy.Control.PublishEvent) lets
    reefy-app-api publish through control's persistent MQTT connection
    without holding the device key. These guard its safety properties."""

    def test_suffix_is_allowlisted(self):
        src = _control_src()
        self.assertIn("CONTROL_PUBLISH_ALLOWED = ('notify',)", src)
        self.assertIn('suffix not in self.CONTROL_PUBLISH_ALLOWED', src)

    def test_publish_requires_connected_client_and_valid_json(self):
        src = _control_src()
        self.assertIn('def _ctl_publish_event', src)
        self.assertIn('self.client.is_connected()', src)
        self.assertIn('json.loads(payload)', src)

    def test_serves_dedicated_sidecar_socket_not_reconciler(self):
        # Must be its OWN socket dir so a sidecar that mounts it can't
        # also reach the reconciler socket in /run/reefy.
        src = _control_src()
        self.assertIn(
            "CONTROL_VARLINK_ADDRESS = 'unix:/run/reefy-sidecar/control.sock'",
            src)
        self.assertIn("io.reefy.Control", src)


class FirmwareUpdateExitCodeTests(unittest.TestCase):
    def test_reefy_update_exit_code_is_logged_and_named(self):
        # A spurious non-zero exit from reefy-update (e.g. an errexit-unsafe
        # cleanup trap firing after a successful write) once masqueraded as
        # an mkfs failure because only stderr was surfaced - reefy-update
        # writes harmless warnings (mkfs.fat's "codepage 850" fallback
        # notice) to stderr. The real exit code is the source of truth and
        # must be logged on every run + named in the error message.
        src = _control_src()
        self.assertIn('[reefy-update] exit code', src)
        self.assertIn('reefy-update failed (exit', src)


class ProvisionFailureReplayTests(unittest.TestCase):
    def test_reconnect_replays_failure_without_retrying_storage(self):
        control = _load_control_module()
        plane = object.__new__(control.ControlPlane)
        plane.client = mock.Mock()
        plane.client.subscribe.return_value = (0, 1)
        plane.topic_prefix = 'reefy/synthetic-public'
        plane.current_uuid = 'synthetic-device'
        plane._register_device = mock.Mock()
        plane._do_provision = mock.Mock(side_effect=RuntimeError('Synthetic storage validation failure'))
        with self.assertRaises(RuntimeError):
            plane._handle_provision({'uuid':'synthetic-device', 'device_cert':'synthetic-certificate'})
        plane.client.reset_mock()
        with mock.patch.object(control.os, 'makedirs'):
            plane._handle_bootstrap_connect(plane.client)
        plane._do_provision.assert_called_once()
        replay = plane.client.publish.call_args
        self.assertIsNotNone(replay)
        self.assertEqual(replay.args[0], 'reefy/synthetic-public/devices/synthetic-device/stage')
        self.assertEqual(json.loads(replay.args[1])['stage'], 'error')
        self.assertEqual(replay.kwargs['qos'], 1)
        self.assertFalse(replay.kwargs.get('retain', False))

    def test_new_attempt_clears_previous_failure(self):
        control = _load_control_module()
        plane = object.__new__(control.ControlPlane)
        plane.client = mock.Mock()
        plane.client.subscribe.return_value = (0, 1)
        plane.topic_prefix = 'reefy/synthetic-public'
        plane.current_uuid = 'synthetic-device'
        plane._register_device = mock.Mock()
        plane._do_provision = mock.Mock(side_effect=[RuntimeError('Synthetic failure'), None])
        payload = {'uuid':'synthetic-device', 'device_cert':'synthetic-certificate'}
        with self.assertRaises(RuntimeError):
            plane._handle_provision(payload)
        plane._handle_provision(payload)
        plane.client.reset_mock()
        with mock.patch.object(control.os, 'makedirs'):
            plane._handle_bootstrap_connect(plane.client)
        plane.client.publish.assert_not_called()


class BootstrapKeyReuseTests(unittest.TestCase):
    def test_reconnect_and_control_restart_preserve_key_and_csr(self):
        import tempfile
        control = _load_control_module()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with mock.patch.object(control.ControlPlane,'ADOPTION_KEY_PATH',str(root/'device.key')):
                plane = object.__new__(control.ControlPlane)
                plane.hostname = 'synthetic-bootstrap'
                plane.bootstrap_uuid = '11111111-1111-4111-8111-111111111111'
                first = plane._generate_keypair_and_csr()
                key = (root/'device.key').read_bytes()
                second = plane._generate_keypair_and_csr()
                self.assertEqual((root/'device.key').read_bytes(),key)
                self.assertEqual(first,second)
                restarted = object.__new__(control.ControlPlane)
                restarted.hostname = plane.hostname
                restarted.bootstrap_uuid = plane.bootstrap_uuid
                self.assertEqual(restarted._generate_keypair_and_csr(),first)
                self.assertEqual((root/'device.key').stat().st_mode & 0o777,0o600)

    def test_bootstrap_commands_subscribe_with_acknowledged_delivery(self):
        control = _load_control_module()
        plane = object.__new__(control.ControlPlane)
        plane.topic_prefix = 'reefy/synthetic-public'
        plane.current_uuid = 'synthetic-device'
        plane._register_device = mock.Mock()
        client = mock.Mock()
        client.subscribe.return_value = (0,1)
        with mock.patch.object(control.os,'makedirs'):
            plane._handle_bootstrap_connect(client)
        client.subscribe.assert_called_once_with('reefy/synthetic-public/devices/synthetic-device/commands',qos=1)


class LifecycleDeliveryTests(unittest.TestCase):
    def test_setup_stage_requests_acknowledged_delivery(self):
        control = _load_control_module()
        plane = object.__new__(control.ControlPlane)
        plane.mode = 'device'
        plane.device_uuid = 'synthetic-device'
        plane.topic_prefix = 'reefy/synthetic-public'
        plane.client = mock.Mock()
        plane._publish_stage('error','Synthetic setup failure')
        self.assertEqual(plane.client.publish.call_args.kwargs.get('qos'),1)
        self.assertFalse(plane.client.publish.call_args.kwargs.get('retain',False))

    def test_app_health_requests_acknowledged_delivery(self):
        control = _load_control_module()
        plane = object.__new__(control.ControlPlane)
        plane.mode = 'device'
        plane.device_uuid = 'synthetic-device'
        plane.topic_prefix = 'reefy/synthetic-public'
        plane.client = mock.Mock()
        plane._publish_instance_event('a1b2c3d4','health','running')
        self.assertEqual(plane.client.publish.call_args.kwargs.get('qos'),1)
        self.assertFalse(plane.client.publish.call_args.kwargs.get('retain',False))


class TailscaleHostnameConfigTests(unittest.TestCase):
    def test_existing_host_name_is_added_only_to_internal_config(self):
        control = _load_control_module()
        plane = object.__new__(control.ControlPlane)
        for nested in (False, True):
            host = {'hostname': 'synthetic-device', 'tailscale': {
                'enabled': True, 'connection_id': 'synthetic-connection'}}
            state = {'host': host} if nested else host
            with mock.patch.object(control.shared, 'load_desired_state', return_value=(state, 'synthetic-path')):
                result = plane._tailscale_config()
            self.assertEqual(result['hostname'], 'synthetic-device')
            self.assertNotIn('hostname', host['tailscale'])
            self.assertEqual(result['connection_id'], 'synthetic-connection')


class BootstrapTerminalRegistrationTests(unittest.TestCase):
    def test_registration_advertises_same_per_boot_key_as_terminal(self):
        import tempfile
        from reefy import bootstrap_terminal
        control=_load_control_module()
        plane=object.__new__(control.ControlPlane)
        plane.bootstrap_uuid='11111111-1111-4111-8111-111111111111'
        plane.current_uuid=plane.bootstrap_uuid
        plane.topic_prefix='reefy/synthetic-owner'
        plane.hostname='synthetic-host'
        plane._generate_keypair_and_csr=mock.Mock(return_value='synthetic-adoption-csr')
        plane._get_mac=mock.Mock(return_value='00:00:00:00:00:01')
        plane._get_hw_info=mock.Mock(return_value={})
        plane._read_device_password=mock.Mock(return_value=None)
        plane._with_compatibility=mock.Mock()
        client=mock.Mock()
        with tempfile.TemporaryDirectory() as root, mock.patch.object(bootstrap_terminal,'KEY_DIR',root):
            plane._register_device(client)
            body=json.loads(client.publish.call_args.args[1])
            self.assertEqual(body['terminal_csr'],bootstrap_terminal.registration_csr(plane.bootstrap_uuid))
            self.assertEqual(body['csr'],'synthetic-adoption-csr')
            self.assertEqual(body['uuid'],plane.bootstrap_uuid)


if __name__ == '__main__':
    unittest.main()
