#!/usr/bin/env bash
# Job-local test dependency, matching the pinned stock firmware OpenSSL source.
set -euo pipefail
umask 077
test_root=$(mktemp -d "${RUNNER_TEMP}/reefy-test-openssl.XXXXXX")
archive="$test_root/openssl.tar.gz"
curl --fail --location --retry 3 --connect-timeout 15 --max-time 180 \
  https://github.com/openssl/openssl/releases/download/openssl-3.5.10/openssl-3.5.10.tar.gz \
  --output "$archive"
printf '%s  %s\n' 809c73022dfbda5dc7c6c6908cb838d59cbbace61c02f4e6b5cbf0b3c456ca03 "$archive" | sha256sum --check
tar -xzf "$archive" -C "$test_root"
prefix="$test_root/runtime"
cd "$test_root/openssl-3.5.10"
./Configure linux-x86_64 no-shared no-tests --prefix="$prefix" --openssldir="$prefix/ssl" > "$test_root/configure.log"
make -j8 > "$test_root/build.log" 2>&1
make install_sw > "$test_root/install.log" 2>&1
# install_sw omits the CLI configuration used by `openssl req`.
install -d -m 755 "$prefix/ssl"
install -m 644 apps/openssl.cnf "$prefix/ssl/openssl.cnf"
"$prefix/bin/openssl" version
"$prefix/bin/openssl" genpkey -algorithm ML-DSA-65 -out "$test_root/probe.key"
"$prefix/bin/openssl" req -new -key "$test_root/probe.key" \
  -subj /O=Reefy/CN=synthetic-ci-probe -out "$test_root/probe.csr"
"$prefix/bin/openssl" req -in "$test_root/probe.csr" -verify -noout
rm "$test_root/probe.key" "$test_root/probe.csr"
printf '%s\n' "$prefix/bin" >> "$GITHUB_PATH"
