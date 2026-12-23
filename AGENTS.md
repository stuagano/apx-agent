# apx-agent Codex Guidance

This repository builds governed data-agent infrastructure for Databricks. The
Python package lives in `python/` (`src/apx_agent`). Browser UI code lives in
`hub/` and the example clients; agent runtimes are Python compiler targets.

## Operating Principles

Apply these to every change:

- Ponytail: choose the smallest approach that works. Reuse existing primitives,
  helpers, declared options, and test patterns before adding new abstractions.
- Ctk: verify claim versus reality. After writing or generating anything, read
  it back and prove the behavior or artifact is real.
- Keep edits scoped to the requested behavior. Do not refactor unrelated files
  or weaken tests to get green.
- Stop and ask before deleting code outside the change scope, weakening or
  skipping a test, deploying, or taking production/external actions.

## Commands

Use the narrowest useful command while iterating, then run the full gate before
claiming a change works:

```bash
make check
cd python && uv run --frozen pytest
cd python && uv run --frozen pytest -k NAME
```

`make check` is the read-after-write gate. It runs the full pytest suite,
including the `*_reality_ctk.py` tests, auto-fixes the Python lockfile registry
metadata before testing, and verifies it again afterward.

The lint suite is configured in `.pre-commit-config.yaml` and enforces local
style constraints such as no skipped tests, no empty-string default coercion, no
invented env defaults, no `object` annotations, and no tuple-return APIs.

## Task Map

See the Task Map and Searching/testing sections in `CLAUDE.md`: where CLI
commands and helper modules live, and how to search and test efficiently.

## Review Style

When asked to review a branch or PR, use code-review stance:

- Lead with findings, ordered by severity.
- Include exact file and line references.
- Focus on bugs, regressions, security/governance risks, behavior drift,
  missing tests, and claim-vs-reality mismatches.
- Keep summary secondary and brief.
- If there are no findings, say that clearly and list remaining test gaps or
  residual risk.

Use this review prompt shape:

```text
Review this branch against origin/main. Use code-review stance: findings first,
severity ordered, exact file/line refs. Focus on bugs, regressions, missing
tests, security/governance risks, and claim-vs-reality drift. Apply apx-agent
Ponytail and Ctk. Do not suggest broad refactors.
```

## Issue Logging

Only log confirmed issues. Do not create speculative issues without evidence.

For each issue, capture:

- title
- severity
- affected files or commands
- evidence
- reproduction steps
- expected behavior
- smallest proposed fix
- suggested labels

Suggested labels:

- `bug`
- `ctk`
- `documentation`
- `security`
- `follow-up`
- `tests`
- `typescript`
- `python`

Use `gh issue create` after preparing an issue body, or paste the issue-ready
block into GitHub when direct GitHub writes are not intended.

## Beads

The hive on `refs/dolt/data` is the work tracker. The `bd` release is the
single line in `scripts/beads/BD_VERSION`. `scripts/beads/setup_bd.sh` installs
that release; workflows and these docs do not hardcode it.

Claim a bead before starting work: `bd update <id> --claim`. Put that bead id
in the pull request title, body, or branch name (`wt/bead/issue/<id>`). The
beads check fails the PR otherwise. Trivial and bot PRs can opt out with the
`beads:exempt` label. `dependabot[bot]` and `github-actions[bot]` are exempt
by author.

Every bead needs acceptance criteria. Create beads with
`bd create ... --acceptance "<one verifiable behavior per line>"` (or add them
later with `bd update <id> --acceptance ...`). A bead created from a GitHub
issue takes its criteria from the issue's "Acceptance criteria" or
"Verification" section. A pull request that closes an issue (Fixes/Closes/
Resolves #N) must carry the graded checklist in its body: an "Acceptance
criteria" section whose items are all `- [x]`, with the evidence on each line.
The `ticket-discipline` skill produces it (`grade`), and the beads check fails
the PR without it. A PR that leaves criteria open uses `Refs #N` and the bead
stays open. `beads:exempt` skips the check. Do not close a bead by hand
without its criteria met and the graded checklist posted as a bead comment.

Opening a GitHub issue creates its bead and comments the id. Closing that
issue closes the bead whose external_ref is the issue URL, and reopening the
issue reopens that bead. A daily sync imports any open issue that sync missed
and reconciles beads whose GitHub issues are already closed or reopened.
Merging the pull request closes the bead of each issue it links with a
closing keyword (Fixes/Closes/Resolves #N), and any issue-less bead named on
a `Bead: <id>` line of the body, and pushes `refs/dolt/data` — the graded
checklist gate applies to both. A bead id merely named elsewhere on the pull
request, and a Refs #N reference, never close a bead; a `Bead:`-named bead
that has a linked GitHub issue still follows that issue. That close passes
`--force` only when every open blocker is an
intake-hold gate. Never delete a closed bead.

## Domain Notes

- The project thesis is "declared, not wired": agent declarations should compile
  to Databricks runtime behavior without hidden hand-wiring.
- Runtime identity and governance matter. Be suspicious of changes that bypass
  Unity Catalog permissions, user identity propagation, approval pauses,
  tracing, or audit metadata.
- For docs, check whether future-tense claims have been overtaken by shipped
  behavior. `ctk.docs_direction` exists for LLM-assisted doc direction review,
  but its verdicts must be backed by exact quoted evidence.
