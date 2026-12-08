#!/usr/bin/env bash
# Shared builder reads the native Buildroot recipe and verifies every cache hit.
set -euo pipefail
umask 077
repository=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)
exec python3 "$repository/tools/ci/pq-test-openssl.py" --jobs 8 "$@"
