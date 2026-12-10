# Shared workflow guidance

Follow the [organization merge policy](https://github.com/Automation-Architecture/aaa-runbooks/blob/main/reference/merge-gate-target-system.md).
No human approving review is required. The hosted gate (policy v3.16, live
2026-12-10; CEO, 10 Dec 2026: "Neon will become the default reviewer now." "Fallback is Claude, and after that,
Codex.") asks Gemini 4 Neon by default with no label, then Claude Opus 5.5, then Codex, then Codex on the API key,
at most two rounds, and requires current-head CI, Linear and risk disclosure.
It blocks P0/P1; repository rules also require resolved conversations and a branch
up to date with its base. When every reviewer is unavailable the gate blocks with
`REVIEWERS_EXHAUSTED`; the SOP's "Review and fixes" says how to retry.
Preserve another person's draft or merge hold. Use normal squash merges pinned
to verified evidence; never admin bypass. Enrolled tasks have the stricter
Codex/P2/browser contract below.
Merges are done by hand (CEO, 2026-11-03): native auto-merge is not used on any
repo, and the gate blocks an armed one with `AUTO_MERGE_ENABLED`. Only the PR's
owner merges it: every PR carries an `Owner:` line (the session that opened it,
from `aaa-owner`), and a passing gate is not permission to merge someone else's
PR. Merge with `aaa-merge <number>`, never a raw `gh pr merge`: every agent
merges as the same GitHub user, so the wrapper's owner check is the only one,
and it refuses (exit 5) when the line names another session. Risky paths require a useful
Risk line, not another human approval. Do not add Autopilot-class listeners.
Enrolled coding-agent tasks follow the same rules as all other work (Brad,
2026-11-19: one standard); see [authorized task delivery](docs/agent-delivery.md)
(GAAA-4596). Its delivery CLI is a local continuation adapter for the Builder, not a
new GitHub listener or a change to the native auto-merge allowlist.
Docs-only PRs use the same App gate and skip review only under its narrow docs rule.

Multi-repo fanouts are [change-sets](docs/multi-repo-change-sets.md): prefer a
shared `.github` / reusable workflow over N orphan PRs; any fanout needs one
Linear tracking issue with an N/N repo checklist and is Done only when every
PR is merged or explicitly abandoned. Required labels:
[pr-factory-labels.md](docs/pr-factory-labels.md).

This repository is the canonical source for copied review/document/request
workflows. Change their behavior here through a reviewed PR, not in downstream
copies. Inspect live rulesets and check producers before changing enforcement;
an emitted App Gate is not proof that GitHub requires it. Keep security,
deployment and independent-review coverage intact.

The rollout monitor is read-only. See [its contract](docs/rollout-monitor.md).
Do not restore its retired branch writer/admin-merger or treat its three-pattern
report as fleet-wide coverage. Complete GAAA-983's staged control, ownership,
negative/clean validation and old-ref/credential checks before declaring this
repository's protected cutover complete.
