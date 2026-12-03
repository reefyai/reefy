# Reefy OS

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
