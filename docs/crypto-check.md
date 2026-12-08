# Device crypto check

Run `sudo reefy-crypto-check` on Reefy OS to inspect active credentials and test
fresh MQTT and Reefy HTTPS connections. It reads the same selected identity and
TLS policy as the device agent. It does not change credentials or configuration,
restart services, subscribe to MQTT topics or publish messages.

Human output uses compact aligned rows that fit a normal 80x24 terminal.
Narrow terminals stack labels above values. Long diagnostics are shortened;
`--json` retains full messages, certificate details and evidence scope.
Interactive terminals use green for passes, red for failures, amber for
incomplete checks and cyan for skipped checks. Status words remain visible
without colour. Redirected output, `TERM=dumb`, and `NO_COLOR` disable colour;
JSON never includes terminal formatting.

```sh
sudo reefy-crypto-check
sudo reefy-crypto-check --json
sudo reefy-crypto-check --local-only
sudo reefy-crypto-check --peer synthetic-peer
```

The report checks:

- Firmware/OpenSSL versions and the strict hybrid TLS bindings.
- The selected MQTT certificate, key match, validity, activation, ML-DSA-65
  certificate chain and installed trust. Retired RSA files are not reported as
  the active identity.
- Fresh MQTT admission, broker certificate, actual TLS version, negotiated
  group and cipher, plus refusal of missing credentials and classical-only
  key exchange. Each probe uses a random client ID without a last will.
- A verified HTTPS health connection to the deployment edge, including its
  negotiated group, cipher and leaf certificate algorithm. This does not check
  the CDN-to-origin connection, every download destination or public-chain
  post-quantum authentication.
- Tailscale enrollment and completed hybrid/classical handshake counters.
  These counters cover all peers since daemon startup. Zero counters can mean
  idle peers; historical counters do not prove a fresh handshake.

`--peer` sends encrypted TSMP traffic to the selected Tailscale peer. A fresh
peer handshake, increased traffic, hybrid counter increase and no classical
counter increase establish a fresh hybrid result. An existing session can carry
encrypted traffic without a new handshake; that result is incomplete. The
checker never resets sessions to force a handshake.

`--local-only` skips MQTT and HTTPS probes and cannot be combined with `--peer`.
It still reads the local Tailscale daemon. Its skipped network checks keep the
overall result incomplete.

Exit codes are `0` for verified requested checks, `1` for a failed check and `2`
for incomplete evidence or invalid arguments. `--json` emits schema version `1`
with overall `status`, `checks` and `scope`. Each check has `name`, `status`,
`message` and `facts`. Check statuses are `PASS`, `FAIL`, `INCOMPLETE` and
`NOT_TESTED`. A pass describes the stated check, not whole-system security.
For example, hybrid HTTPS encryption can pass while its certificate
authentication remains classical.

Reports omit private keys, tokens, device/account identifiers, certificate
subjects and peer addresses. The command needs root to inspect protected MQTT
credentials and uses bounded connections. It is an on-demand diagnostic, not a
startup requirement.

## Validation

Run host tests with:

```sh
python3 -m unittest discover -s board/reefy/reefy/tests -p test_crypto_check.py -v
```

The coordinated service E2E identity fixture executes the installed command in
human, JSON and local-only modes and verifies credential and daemon preservation.
It also exercises colour through a real terminal and checks `NO_COLOR`.
Host tests generate actual ML-DSA certificates and check key mismatches and expiry.

## Unadopted devices

The same command verifies the new bootstrap identity before adoption. In the
JSON `mqtt_certificate` check, an activated bootstrap identity reports
`mode: "bootstrap"`, `profile: "mldsa65-bootstrap-v1"`, and
`activation_complete: true`. Its public key, certificate signature and chain
must pass the ML-DSA-65 checks. A passing MQTT connection additionally verifies
TLS 1.3 and mandatory X25519MLKEM768 using that identity.

The checker selects the active per-boot certificate under
`/run/reefy/bootstrap-identity/`; inspecting shipped image authorization files
alone does not establish which certificate the agent uses. Enrollment that has
not completed reports incomplete evidence. An unadopted device may also lack
Tailscale enrollment, so inspect individual checks when the overall result is
incomplete.

Firmware declares crypto support in `protocols.crypto.profiles` inside
`/usr/share/reefy/compatibility.json`. The initramfs copy and legacy upgrade
guards are generated from that declaration. This advertises supported protocols;
the checker verifies the active identity and actual connections.
