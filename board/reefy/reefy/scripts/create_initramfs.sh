#!/bin/bash

set -euxo pipefail

INITRAMFS="${BINARIES_DIR}/rootfs-reefy.cpio"
INITRAMFS_DIR="${BINARIES_DIR}/rootfs-reefy"

# Create initramfs structure
rm -rf "${INITRAMFS_DIR}"
mkdir -p "${INITRAMFS_DIR}"
mkdir -p "${INITRAMFS_DIR}/bin"
mkdir -p "${INITRAMFS_DIR}/sbin"
mkdir -p "${INITRAMFS_DIR}/usr/bin"
mkdir -p "${INITRAMFS_DIR}/usr/sbin"

# Copy statically linked busybox into initramfs
cp "${TARGET_DIR}/bin/busybox" "${INITRAMFS_DIR}/bin"

# Generate the complete protected payload before assembling/signing the UKI.
SCRIPTS="${BR2_EXTERNAL_REEFY_PATH}/board/reefy/reefy/scripts"
mkdir -p "${INITRAMFS_DIR}/etc"
python3 "${SCRIPTS}/create_verity.py" \
    "${BINARIES_DIR}/rootfs.squashfs" \
    "${INITRAMFS_DIR}/rootfs.squashfs.verity" \
    "${INITRAMFS_DIR}/etc/veritytab" \
    --veritysetup "${HOST_DIR}/sbin/veritysetup" \
    --metrics "${BINARIES_DIR}/verity-build-metrics.json"

# Host readelf inspects target ELF dependencies without executing target code.
python3 "${SCRIPTS}/copy_initramfs_tools.py" "${TARGET_DIR}" "${INITRAMFS_DIR}" \
    --readelf readelf /sbin/dmsetup /usr/sbin/efibootmgr /sbin/blkid \
    /usr/lib/systemd/systemd-veritysetup
cp "${SCRIPTS}/verity-init.sh" "${SCRIPTS}/verity-recover.sh" \
    "${SCRIPTS}/verity-monitor.sh" "${SCRIPTS}/verity-boot-guid.sh" "${INITRAMFS_DIR}/"

# Place init script
cp "${BR2_EXTERNAL_REEFY_PATH}/board/reefy/reefy/scripts/init" "${INITRAMFS_DIR}"

# One authored compatibility declaration; legacy guards are generated for older
# firmware, which must still be able to validate an upgrade to this image.
PYTHONDONTWRITEBYTECODE=1 python3 - "${TARGET_DIR}" "${INITRAMFS_DIR}" <<'CAPABILITY_PY'
from pathlib import Path
import shutil
import sys
root, destination = map(Path, sys.argv[1:])
sys.path.insert(0, str(root/'usr/lib/reefy'))
from reefy.compatibility import load_manifest, boot_policy_files
source = root/'usr/share/reefy/compatibility.json'
manifest = load_manifest(source)
copy = destination/'usr/share/reefy/compatibility.json'
copy.parent.mkdir(parents=True, exist_ok=True)
shutil.copyfile(source, copy)
for relative, data in boot_policy_files(manifest).items():
    (destination/relative).write_bytes(data)
CAPABILITY_PY

# cpio initramfs
pushd "${INITRAMFS_DIR}"
find . -print0 | LC_ALL=C sort -z | cpio --null -ov --reproducible --format=newc > "${INITRAMFS}"
popd

python3 "${SCRIPTS}/initramfs_inventory.py" "${INITRAMFS_DIR}" "${INITRAMFS}" \
    "${BINARIES_DIR}/initramfs-files.json"

echo Output: "${INITRAMFS}"
