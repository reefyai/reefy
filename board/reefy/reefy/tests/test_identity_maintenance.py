"""Renewal policy, boot admission and reconnect scheduling regressions."""
import threading
from types import SimpleNamespace
import unittest
from unittest import mock

import _bootstrap
from test_control import _load_control_module
from reefy import identity_mtls
from reefy import identity_maintenance as maintenance


class IdentityMaintenanceTests(unittest.TestCase):
    def test_renewal_starts_with_thirty_days_remaining(self):
        selected = ('synthetic.crt', 'synthetic.key', dict(profile=identity_mtls.PROFILE, needs_activation=False))
        with mock.patch.object(identity_mtls, 'active_bundle', return_value=selected), \
             mock.patch('subprocess.run', return_value=SimpleNamespace(returncode=0)) as execute:
            self.assertFalse(identity_mtls.needs_migration('device.crt', 'device.key'))
        self.assertEqual(execute.call_args.args[0][3], str(30*86400))

    def test_boot_starts_maintenance_before_mqtt_can_authenticate(self):
        module = _load_control_module()
        plane = object.__new__(module.ControlPlane)
        plane.mode = 'device'
        plane._identity_migration_started = False
        plane._identity_wakeup = threading.Event()
        plane.client = mock.Mock()
        plane.ca_cert, plane.client_cert, plane.client_key = 'ca.crt', 'device.crt', 'device.key'
        plane.transport, plane.broker, plane.port = 'tcp', 'synthetic.invalid', 443
        plane._start_connection_watchdog = mock.Mock()
        plane._start_tailscale_monitor = mock.Mock()
        plane._start_control_varlink = mock.Mock()
        observed = []
        def first_connection(*args, **kwargs):
            observed.append(plane._identity_migration_started)
            raise KeyboardInterrupt
        with mock.patch.object(module, 'configure_client'), \
             mock.patch.object(module, 'connect_client', side_effect=first_connection), \
             mock.patch.object(module.threading, 'Thread'):
            with self.assertRaises(KeyboardInterrupt):
                plane.run()
        self.assertEqual(observed, [True], 'Expired MQTT credentials must not prevent the recovery worker starting')

    def test_reconnect_wakes_the_existing_worker_once_per_connection(self):
        module = _load_control_module()
        plane = object.__new__(module.ControlPlane)
        plane.mode = 'device'
        plane._identity_migration_started = True
        plane._identity_wakeup = threading.Event()
        plane._subscribe_confirmed = threading.Event()
        with mock.patch.object(module, 'log'), mock.patch.object(module.threading, 'Thread') as thread:
            plane.on_subscribe(None, None, 1, [1])
            self.assertTrue(plane._identity_wakeup.is_set())
            plane._identity_wakeup.clear()
            plane.on_subscribe(None, None, 2, [1])
            self.assertFalse(plane._identity_wakeup.is_set(), 'Additional SUBACKs must not trigger repeated checks')
            plane._subscribe_confirmed.clear()
            plane.on_subscribe(None, None, 3, [1])
            self.assertTrue(plane._identity_wakeup.is_set())
        thread.assert_not_called()

    def test_committed_expired_identity_keeps_renewal_pending_after_crash_recovery(self):
        from reefy import identity_migration, identity_recovery
        module = _load_control_module()
        plane = object.__new__(module.ControlPlane)
        plane.mode = 'device'
        plane.client_cert, plane.client_key = 'device.crt', 'device.key'
        plane.client = mock.Mock()
        with mock.patch.object(identity_migration, 'active_bundle', return_value=(None, None, {'profile':identity_mtls.PROFILE})), \
             mock.patch.object(identity_mtls, 'needs_migration', return_value=True), \
             mock.patch.object(identity_recovery, 'renew', return_value=True), \
             mock.patch.object(module.subprocess, 'run'), mock.patch.object(module, 'log'):
            self.assertTrue(plane._maintain_identity_once(),
                'Recovering an activation ACK must not mark an expired identity healthy for a full day')
        plane.client.disconnect.assert_called_once()

    def test_healthy_worker_checks_once_then_waits_a_full_day(self):
        state = dict(stop=False)
        wakeup = mock.Mock()
        wakeup.wait.side_effect = lambda timeout: state.update(stop=True)
        check, error = mock.Mock(return_value=False), mock.Mock()
        maintenance.run(check, wakeup, lambda: state['stop'], error)
        check.assert_called_once()
        wakeup.wait.assert_called_once_with(86400)
        error.assert_not_called()

    def test_pending_work_backs_off_and_health_resets_retry_delay(self):
        state = dict(stop=False)
        waits = []
        wakeup = mock.Mock()
        def wait(timeout):
            waits.append(timeout)
            state['stop'] = len(waits) == 3
        wakeup.wait.side_effect = wait
        with mock.patch.object(maintenance.random, 'uniform', side_effect=lambda low, high: high):
            maintenance.run(mock.Mock(side_effect=[True, False, True]), wakeup, lambda: state['stop'], mock.Mock())
        self.assertEqual(waits, [60, 86400, 60])

    def test_reconnect_arriving_during_check_is_not_lost(self):
        wakeup = threading.Event()
        attempts = []
        def check():
            attempts.append(True)
            wakeup.set()
            return False
        maintenance.run(check, wakeup, lambda: len(attempts) == 2, mock.Mock())
        self.assertEqual(len(attempts), 2)


if __name__ == '__main__':
    unittest.main()
