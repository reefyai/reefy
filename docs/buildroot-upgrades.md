# Buildroot release upgrades

## Current source pin

Reefy pins the stable Buildroot 2026.11 release at
`fdd5941e9753447802dc5fdcd67da3fc31f86659`. Its unmodified package recipes supply
OpenSSL 3.5.10 LTS, Go 1.27.4 and Python 3.14.10. Reefy selects Linux 6.18.67 LTS independently of the Buildroot release.

`tools/ci/prepare-buildroot.py` verifies the exact revision and refuses tracked
checkout changes. Host crypto tests use the same OpenSSL source version and
checksum through the shared `tools/ci/pq-test-openssl.py` builder. Both CI
wrappers use this helper; cache receipts bind the native recipe, compiler, build
flags and executable digest, and every reuse verifies real ML-DSA operations.
Firmware builds use a separate release-specific output directory,
retaining the shared download and compiler caches and the preceding release's
output for independent validation. Published qualification evidence keeps its
original source, run and artifact identities.

Sources: [Buildroot release](https://buildroot.org/news.html),
[pinned OpenSSL recipe](https://gitlab.com/buildroot.org/buildroot/-/blob/fdd5941e9753447802dc5fdcd67da3fc31f86659/package/libopenssl/libopenssl.mk).

## External package and workaround audit

The 2026.11 source supplies Go 1.27.4, Python 3.14.10 and the public CA data
used by the existing trust checks. Earlier local compiler and CA-data backports
remain retired; the fail-closed provenance and installed-store checks remain.

| Integration | Upstream 2026.11 | Reefy disposition |
| --- | --- | --- |
| open-vm-tools | 13.1.0 includes the old declaration fix | Remove the 11.3.5-only GNU C17 override and its warm-rebuild hook. |
| Tailscale | 1.104.2; merged-bin link handling and module proxy are upstream | Keep unmodified 1.106.3 through the external recipe; use the upstream proxy default. |
| Python TLS policy | Python 3.14.10 lacks the required policy setters/group report | Keep the existing private bindings to OpenSSL's public APIs. |
| Intel Wi-Fi | New linux-firmware 20261019 archive | Retain all 34 selected files across 31 families and unchanged kernel-source checks; refresh reviewed payload hashes. |
| MediaTek USB firmware | Required selections remain absent | Keep the package archive additions. |
| Public CA installation | Warm installs retain the old Mozilla directory | Keep package-owned cleanup and independent MQTT trust preservation. |
| ensurepip | Upstream bundles the corrected CA data | Keep verification/provenance without reapplying retired patches. |
| Ansible/resolvelib and thin-provisioning-tools | No equivalent native recipes | Use Ansible 2.20.12 with native setuptools; retain the narrow wheel metadata patch and other external recipes. |
| GPU/NPU, Realtek drivers, Borg, mgmt and SEV utilities | No equivalent recipes matching these integrations | Keep the existing packages; native legacy NVIDIA 390.151 does not replace the R595 provider. |

Mgmt's x/tools v0.50.0 importer remains required with Go 1.27's export format;
the existing real baseline/fixed generator check remains in CI. The Linux
6.18.67 source pin and matching headers remain explicit choices independent
of Buildroot's default kernel selection.

The Intel archive review verifies Buildroot's source checksum, preserves the
same file names, calibration coverage and kernel source hashes, and runs the
unchanged pruning/compression verification for target and image outputs. It
retains rejection of changed inputs and preservation of unrelated firmware.

Ansible 2.20.12 includes upstream maintenance and security fixes and accepts
native setuptools 84.2.1. The wheel-only build metadata patch remains necessary
for the native wheel version. The warm-cache guard refreshes only the selected
Ansible package when its patched metadata is stale; other package outputs remain.

The retained initramfs follows native ELF linkage and required FDO runtime
library notes, including alternative SONAMEs, recursively within the target
filesystem. Missing required dependencies stop assembly; optional features are
excluded. Build artifacts retain per-file dependency reasons, sizes and hashes,
a complete initramfs inventory and the final CPIO size. Native systemd 262's
verity helper declares libcryptsetup through these runtime notes.

## Earlier base-release migration

The original base migration replaced 2025.11.3 with upstream 2026.08
(`d5180309b1b66ef3b8eaccca70ad69be8e0729a1`).
Buildroot now supplies python-varlink 32.1.0, so the duplicate external
recipe is removed without changing the Varlink runtime version.
That migration used Ansible 2.20.3. Relax only its build metadata from
`wheel == 0.45.1` to `wheel >= 0.45.1`, and declare the setuptools and wheel
host dependencies explicitly. An isolated build with setuptools 80.9.0 and
wheel 0.47.0 passes with normal dependency checks enabled. No private wheel
package or global host-tool downgrade is used.
That migration kept Linux explicitly pinned to 6.18.54. Kernel/provider build identity
checks still apply; a toolchain change can change the kernel ABI digest even
when the Linux version is unchanged.

Selected package changes:

| Component | Previous release | 2026.08 |
| --- | --- | --- |
| Go | 1.25.7 | 1.26.6 |
| systemd | 257.10 | 258.7 |
| xfsprogs | 6.11.0 | 6.19.0 |
| LVM2 | 2.03.31 | 2.03.31 |
| thin-provisioning-tools (Reefy recipe) | 1.3.2 | 1.3.4 |

The newer xfsprogs includes upstream fixes released after 6.11.0. This does
not establish that any particular intermittent filesystem-check failure is
fixed; retain the existing non-modifying checks and regression assertions.

The external thin-provisioning-tools recipe upgrades to 1.3.4 for upstream
fixes to damaged-metadata bounds/offset checks and metadata pack/unpack
flushing. The check/dump/repair command definitions and thin superblock
structure are unchanged from 1.3.2. Verify the generated Cargo archive with
Buildroot's pinned Cargo toolchain and locked dependencies; do not reuse a
checksum from an older Cargo archive format or disable download verification.

## Earlier open-vm-tools compatibility

The earlier 11.3.5 source needed a package-only GNU C17 override under GCC 15.
Buildroot 2026.11 supplies 13.1.0, which includes the upstream declaration fix,
so the override and its compiler-mode cache invalidation are retired.
[Upstream issue #750](https://github.com/vmware/open-vm-tools/issues/750) and
[the 13.0.0 release notes](https://github.com/vmware/open-vm-tools/blob/stable-13.0.0/ReleaseNotes.md)
record the original failure and fix.

## GPU provider refresh

Update NVIDIA's R595 production driver to 595.104.02 with matching open
modules, GSP firmware and userspace, plus Container Toolkit 1.20.1. The
provider publisher is pinned to the reviewed source in
[the NVIDIA update PR](https://github.com/reefyai/reefy-nvidia/pull/2).
Verified installer inputs and payload layout do not establish GPU runtime
compatibility; exact-kernel compilation and hardware validation remain gates.

Update the AMD driver and matching firmware to 31.60 through
[the AMD update PR](https://github.com/reefyai/reefy-amd/pull/3), retaining
Container Toolkit 1.3.0 and the current official AMD-SMI package. Package
sizes and hashes match AMD's published Ubuntu 24.04 apt metadata. Validate
the stock source against the candidate Linux 6.18.64 and the supported GPUs.

## Build cache and image versions

Do not reuse a previous Buildroot release's output tree. The firmware
workflow uses `/buildroot-cache/output-buildroot-2026.11-fdd5941e`, retaining the
shared download and compiler caches. The old output directory is preserved
for independent validation of the preceding release.

The existing image version format remains unchanged. Serialized CI builds
allocate the next sequence from the highest current-day counter in the new
output, the legacy output and a shared counter outside the output trees.
The allocator mirrors the result back to the legacy counter so alternating
release branches cannot reuse an already allocated version. Invalid counters
or dates going backwards stop publication. Firmware jobs must remain
serialized on the build runner.

## systemd EFI runtime support

Enable `BR2_PACKAGE_SYSTEMD_EFI=y` for Reefy's UEFI firmware. Without it,
systemd 258.7's `efi_has_tpm2()` fallback returns `-EOPNOTSUPP` from a Boolean
function, which evaluates to true. With TPM userspace support enabled, the
TPM generator then waits for absent TPM devices and delays system
initialization by the default 90-second device timeout.

Enabling the stock EFI runtime support allows actual firmware TPM detection.
Keep TPM support and reboot assertions intact; do not mask the TPM target,
increase test deadlines to hide the delay or patch vendor C source. This
option does not enable installation of systemd-boot as Reefy's bootloader.

Buildroot does not automatically invalidate a configured package when its
options change. The CI systemd configuration guard compares the generated
`ENABLE_EFI` value with the selected option, clears a stale systemd package
before building and verifies the compiled configuration afterward. Merely
regenerating `.config` can otherwise ship a new image with the old systemd
binary.

Validate the built image on a UEFI QEMU guest without a TPM: firmware TPM
support must be reported absent and boot must not wait for `dev-tpm0.device`
or `dev-tpmrm0.device`. Retain multi-boot journal, identity and application
recovery checks. The observed reboot time also includes late shutdown and
firmware loading; removing this startup delay does not establish that all
other reboot delays are resolved.

## Validation

Run the unchanged-release fixes first, then the combined release-upgrade
candidate. Avoid overlapping full software suites or running a cold firmware
build alongside a six-worker suite on the same host. Preserve shared firmware
fixtures and fresh A/B and rollback builds. Record each exact firmware and
harness revision, package versions, scenario results and elapsed time.

Before promotion, verify:

- The Linux build config accepts the defconfig without legacy selections or
  unmet dependencies, and requested packages remain enabled.
- Firmware compilation and all exact-build provider publications succeed.
- The full six-worker QEMU suite passes, including provisioning, persistent
  journal history, storage checks, offline cached startup, A/B and rollback.
- Hardware gates cover the supported GPU providers before a release upgrade
  is promoted to production.

See upstream's [release notes](https://buildroot.org/news.html) and
[migration guidance](https://buildroot.org/downloads/manual/manual.html#_migrating_to_new_buildroot_versions).

## Provisioning discovery under parallel load

The one-time existing-volume `vgscan` uses a bounded 60-second deadline.
Record elapsed time on success. Before terminating a timed-out scan, record
its process state, kernel wait channel/stack and CPU, memory and I/O pressure,
plus bounded command output. Discovery errors stop provisioning; do not
retry blindly or proceed to new data-volume creation after an incomplete scan.
This does not change six-worker E2E execution or the overall adoption deadline.
A longer command budget accommodates transient startup contention but does
not establish the cause of a previous timeout.

Native Docker 29 uses containerd image storage on fresh installations. Its
store is configured separately from Docker's `data-root`, at
`/mnt/reefy-data/containerd`. Both daemons wait for boot storage setup and
require a writable supported data filesystem before starting. First adoption
starts them after persistent storage mounts. Existing Docker image-store
selection and data are retained across upgrades.


The R595 security refresh advances the same components to 595.112.13 for
CVE-2026-65152. The pinned NVIDIA provider publisher uses the same verified
installer to package GSP firmware and userspace with the Buildroot modules.
The provider and firmware are qualified together on the protected GPU gate.
