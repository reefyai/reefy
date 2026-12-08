"""Repeated guarded starts preserve the verified read-only boot mount."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

SCRIPT = Path(os.environ.get('REEFY_TEST_BOOT_MOUNT_SCRIPT', str(
    Path(__file__).parents[1] / 'rootfs-overlay/usr/bin/boot-reefy-storage.sh')))


class BootMountTests(unittest.TestCase):
    def exercise(self, records='', starts=1, mount_failure=False,
                 created='253:1 vfat ro,relatime', identified=True):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state, calls = root / 'state', root / 'calls'
            state.write_text(records)
            definitions = SCRIPT.read_text().split('if [ "${1:-}" = --recover ]; then')[0]
            shims = r'''
get_active_slot() { ACTIVE_LABEL=reefy-a; }
blkid() { [ "$IDENTIFIED" = yes ] && printf '/dev/synthetic-esp\n'; }
mkdir() { :; }
mountpoint() { test -s "$BOOT_TEST_STATE"; }
lsblk() {
    case " $* " in
        *' --raw '*) printf '253:1\n' ;;
        *) printf '253:1  \n' ;;  # Native table output has column padding.
    esac
}
findmnt() { cat "$BOOT_TEST_STATE"; }
mount() {
    printf 'mount\n' >> "$BOOT_TEST_CALLS"
    [ "$MOUNT_FAILURE" = no ] || return 7
    printf '%s\n' "$CREATED" >> "$BOOT_TEST_STATE"
}
'''
            command = definitions + shims + '\n' + '\n'.join(
                'mount_reefy_usb' for _ in range(starts))
            result = subprocess.run(['bash', '-c', command], text=True,
                capture_output=True, env=dict(os.environ,
                    BOOT_TEST_STATE=str(state), BOOT_TEST_CALLS=str(calls),
                    CREATED=created, IDENTIFIED='yes' if identified else 'no',
                    MOUNT_FAILURE='yes' if mount_failure else 'no'))
            count = len(calls.read_text().splitlines()) if calls.exists() else 0
            return result, count, state.read_text()

    def test_repeated_starts_mount_once(self):
        result, calls, _ = self.exercise(starts=6)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, 1)

    def test_verified_existing_mount_and_alias_are_reused(self):
        result, calls, records = self.exercise('253:1 vfat ro,relatime\n', starts=6)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, 0)
        self.assertEqual(records, '253:1 vfat ro,relatime\n')

    def test_consistent_legacy_overmounts_do_not_grow(self):
        before = '253:1 vfat ro,relatime\n' * 3
        result, calls, after = self.exercise(before, starts=6)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, 0)
        self.assertEqual(before, after)

    def test_unexpected_mount_is_rejected_without_mounting(self):
        for records in ('253:2 vfat ro\n', '253:1 ext4 ro\n',
                        '253:1 vfat rw\n', '253:1 vfat ro,rw\n', '253:1 vfat ro unexpected\n',
                        '253:1 vfat ro\n253:2 vfat ro\n',
                        '253:1 vfat ro\n253:1 vfat rw\n'):
            with self.subTest(records=records):
                result, calls, after = self.exercise(records)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(calls, 0)
                self.assertEqual(after, records)

    def test_mount_failure_is_not_ignored(self):
        result, calls, state = self.exercise(mount_failure=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(calls, 1)
        self.assertEqual(state, '')

    def test_new_mount_is_verified(self):
        for created in ('253:2 vfat ro', '253:1 vfat rw', '253:1 ext4 ro'):
            with self.subTest(created=created):
                result, calls, _ = self.exercise(created=created)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(calls, 1)

    def test_unidentified_existing_mount_is_rejected(self):
        result, calls, records = self.exercise('253:1 vfat ro\n', identified=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(calls, 0)
        self.assertEqual(records, '253:1 vfat ro\n')
