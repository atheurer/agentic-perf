# Pull request workflow

How to review, update, validate, and land a pull request, one at a time. Lint
and test commands are in [development.md](development.md#hooks-and-validation)
and are not repeated here. The helper `pr-cycle` reports PR and check state
deterministically. Run it from the repository root as
`.agents/skills/agentic-perf-pr-cycle/scripts/pr-cycle.py`; this page calls it
`pr-cycle`. The workflow does not depend on it.

Keep source review, implementation, runtime validation, and cleanup scoped to
the selected PR.

## Choose one PR

- Refresh the open PR backlog and inspect author, size, changed paths, base
  age, current head, and check state (`pr-cycle backlog`).
- Start with a PR whose behavior and validation can be understood in
  isolation. Changed-line count helps with triage, but generated files,
  security-sensitive paths, migrations, and runtime behavior can make a small
  diff higher risk.
- Complete review, fixes, validation, CI, and the authorized landing step for
  one PR before selecting another.

## Keep the workspace safe

- Keep source-review worktrees separate from managed runtime instances
  ([multi-instance.md](multi-instance.md)).
- Before starting another backlog item, inspect the instances created for this
  workflow. Preserve the default instance and any instance with active work,
  pending guidance, a related open PR or issue, local changes, or uncertain
  status.
- Clean up only an instance that is confirmed inactive, clean, and no longer
  needed. Verify the instance and worktree paths first; remove only its
  runtime state and worktree. Handle its Git branch separately. If the
  cleanup helper reports an unregistered worktree, stop and verify the paths
  rather than forcing removal.

## Establish the base and isolate review

- Confirm the primary checkout is clean, synchronize `origin/main`, and record
  its immutable SHA. Inspect the PR base and head SHAs, author, files, full
  diff, commits, and current checks (`pr-cycle state PR`).
- Record the expected remote PR head and stop before pushing if it changes
  during the review.
- Fetch the exact PR head into a dedicated review worktree. Keep it separate
  from managed development-instance worktrees and unrelated checkout changes.
- If the PR is based on stale `main`, rebase or replay its exact head onto the
  recorded current-main base in a fresh worktree. Resolve conflicts
  deliberately and review the complete result, not only the original patch.
- Establish a clean-main baseline for relevant validation when needed to
  identify pre-existing failures. A baseline failure must be understood before
  attributing the same failure to the PR; do not silently fix main-side
  failures in the PR.
- Do not create a managed runtime instance solely for source review or unit
  tests. Use one only when runtime validation is relevant and authorized.

## Review independently and fix

- Review the complete diff independently from its implementation, with
  actionable findings and severity. The reviewer should not implement its own
  findings. Trace changed contracts through their producers, consumers,
  schemas, prompts, and tests ([reviewing.md](reviewing.md)).
- Classify each finding as **PR-introduced** or a **review-discovered
  follow-up**. Fix material PR-introduced correctness, security, or behavior
  findings before push. Track pre-existing follow-ups separately: file a
  focused issue when appropriate and link it to the PR. Do not describe a
  pre-existing defect as a regression.
- Keep fixes within the PR's intent. After each fix, review the complete
  updated diff and repeat the affected checks.
- For changes to MCP actions, providers, dispatch, or audited side effects,
  build a focused path matrix. Where applicable, cover success, rejection,
  transport failure, ambiguous failure after send, timeout, cancellation,
  retry classification, redaction, context identity, and exactly one terminal
  event. Use the existing audit policy and inventories rather than weakening
  them to make a change pass. For filesystem changes, check the audited wrapper
  rules and the exact side-effect inventory: read-only access and mutations
  have different policy requirements.

## Validate the final tree

- After every implementation or generated-file change, format the changed
  files before testing, inspect the complete diff and `git diff --check`, and
  run the commands in [development.md](development.md#hooks-and-validation).
  For code-bearing PRs, run focused tests and the full suite before push.
  Documentation-only PRs may skip local tests; their required CI checks remain
  a gate. Re-run affected validation after the final edit: a previous green
  result does not validate a changed tree.
- If formatting or linting changes files, inspect the new diff and rerun the
  checks it affects. Treat unexplained test failures and new resource,
  descriptor, or database warnings as unresolved until understood. Compare
  against clean current main when needed to tell a PR regression from a
  baseline or environment problem. Do not push around a failure.
- Run live or runtime validation only when the change needs it and the user or
  workflow authorizes it. Use [multi-instance.md](multi-instance.md) and
  [live-ticket-gate.md](live-ticket-gate.md). Confirm services remain healthy
  after startup and use the intended instance for authenticated commands. A
  started process or partial test is not evidence of a green result.
- Run GitHub, managed-instance lifecycle, SSH, live-ticket, and
  credential-dependent commands only in an execution context that has the
  intended identity and configuration. Never expose secret values in prompts,
  logs, issues, or review artifacts.

## Push, monitor, and land

- Commit validated source, tests, inventories, and mechanical formatting
  together. Confirm the destination branch and that its remote head is still
  the reviewed SHA before pushing. Use a lease-protected update when rewriting
  history; never use an unconditional force push.
- After the push, record the new commit SHA and verify that every check belongs
  to that SHA and reaches a successful conclusion:
  `pr-cycle state PR --expect SHA`. Missing, stale, pending, cancelled, or
  failed checks are not green, and a passing summary job does not make up for
  a failed job.
- On a CI failure, inspect the exact job and logs, fix the cause, validate
  again, request another independent review, then push and monitor the new SHA.
- Land only after review, required local and runtime validation, and CI are
  clear, and the user or repository policy authorizes the merge.
- When opening or updating a PR, take attribution from its commits:
  `scripts/ai-attribution pr` ([development.md](development.md#ai-attribution)).

## Handoff

Report the PR and author, why it was selected, base and final SHAs, the
worktree or instance used, review findings and follow-ups, files changed,
focused and full validation results, check state for the final SHA, and the
merge result or remaining blocker.
