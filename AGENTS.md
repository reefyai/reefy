# Reefy OS

## Instruction sources and publication

- Keep `AGENTS.md` tracked and public-safe. Shared build, test, security and
  contribution rules belong in version control.
- Before operator, deployment or hardware work, read
  `.reefy-local/operator-instructions.md` if it exists. If the required local
  context is absent, obtain it from the operator; never invent access.
- Keep `.reefy-local/` and `AGENTS.override.md` untracked. Never force-add them,
  copy private context into public material, or publish it through GitHub APIs.
- Prefer the explicit local instruction source above to an override file that
  could replace these shared rules. Review instruction changes for private paths,
  credentials, account identifiers, endpoints and fleet data before publication.

## Buildroot package policy

- Prefer Buildroot's native package recipe, version and verified source hashes
  whenever they meet Reefy's functional, compatibility and security requirements.
  Use its maintained LTS choice when suitable; a newer release alone does not
  justify a separate package pin or override.
- Keep an external recipe, version override or source patch only for a
  demonstrated requirement that native Buildroot does not satisfy. Document the
  gap and the condition for removing the exception.
- Audit every exception when upgrading Buildroot. Remove redundant recipes,
  overrides, patches and rebuild hooks once upstream meets the requirement,
  retaining the relevant regression and installed-artifact checks.
- Pin the Buildroot release itself for reproducibility. Test-runtime pins should
  mirror the selected firmware package where version matching matters, rather
  than introduce an independently maintained product version.

## Reuse and single sources of truth

- Before adding a manifest, capability registry, configuration file, protocol
  envelope, parser, client or build helper, inspect existing project mechanisms
  and maintained upstream libraries. Extend the established owner when suitable.
- Author each capability, security policy and dependency pin in one canonical
  place. Generate required representations or enforce their equivalence with
  committed checks; do not maintain independent copies by hand.
- For a custom replacement, document the concrete gap, why reuse cannot meet the
  requirement, and the condition for retiring it. Preserve distinct trust
  boundaries and independent acceptance checks when sharing implementation.
- Include a reuse assessment in review before final qualification. Changes to
  existing public contracts still require approval of the concrete contract.

## Python TLS patch retirement

- Keep the Python 3.14 TLS bindings patch on Buildroot 2026.11. Target
  Buildroot 2027.02 LTS for the Python 3.15 migration instead of a standalone
  Python backport. Confirm the released recipe supplies the required APIs.
- When upgrading to Python 3.15 or later, migrate TLS policy and diagnostics
  to the public SSL APIs, then remove
  `board/reefy/reefy/patches/python3/0001-private-openssl-tls-policy-setters.patch`,
  `tools/ci/python-tls-policy.py` and their dedicated CI hooks. Preserve
  installed-runtime checks and real positive/negative handshake, renewal and
  recovery coverage; qualify the resulting firmware through dev E2E and hardware.

## Efficient build and test iteration

- Batch related implementation changes and freeze the candidate before full
  qualification. Use focused checks for quick feedback while preparing it.
- If a change makes an owned in-progress firmware build obsolete, preserve its
  logs and cancel it through the workflow before starting the replacement.
  Reuse valid download/compiler caches and completed package outputs through the
  normal build guards. Do not cancel a build for changes outside its inputs,
  such as service-only tests or documentation. Never cancel unrelated work.
- Diagnose a failed test before retrying. For an unchanged candidate and test
  definitions, use the established continuation mechanism to run only failed and
  unrun coverage, retaining valid passing evidence and all original failures.
- A firmware, backend or test-code fix can invalidate earlier passes. Run the
  failed test and related regressions first, then qualify the affected final
  candidate. Cross-source evidence reuse requires verified scope and provenance;
  never assemble arbitrary passes or claim an older run tested newer code.
- Run isolated broker/lifecycle acceptance through the full `--all` runner,
  alongside software scenarios. Do not run and wait for a separate complete
  isolated batch as a normal prerequisite. Use standalone runs for targeted
  diagnosis and let the runner reuse complete, valid exact-candidate results.
- Regular unit/build CI remains separate and required; `--all` does not replace
  every CI workflow. Run independent checks concurrently when resource policy
  permits, and retain all required green results before qualification completes.
- Preserve default parallelism, shared fixtures, required fresh A/B/rollback
  builds, isolation, cleanup, security assertions and readiness limits. Avoid
  duplicating complete valid results or overlapping full suites.

## Commit history

- Organize commits by logical change. Fold follow-up corrections, test repairs
  and documentation revisions into the commit that introduced the affected
  change, leaving its final reviewed form in history.
- Keep related implementation and regression tests together. Keep independent
  features separate; do not default to one commit per pull request.
- Public documentation should contain the final concise explanation, without
  intermediate drafts or implementation backlogs.
- For authorized rewrites of published history, retain recovery references,
  verify final file contents, preserve original test and artifact SHAs, and use
  explicit force-with-lease checks. Rewriting history does not authorize a merge
  or deployment.
