## Change

Describe the problem and resulting behavior.

Linear: <!-- A card this pull request finishes goes on the Linear line as the card key (for example 'Linear: GAAA-n'). A card it only serves goes as 'Related to GAAA-n', never 'Part of'. A pull request that does not finish a card must keep that card's key out of its branch name and title. -->

Owner: <!-- the session that opened this PR: run `aaa-owner` (e.g. claude-code:2af64eae or codex:8a1b2c3d4e5f); a person writes their name. Only the owner merges this PR. -->

## Reviewer

<!-- No label is needed: the gate asks Gemini 4 Neon first (policy v3.16, live 2026-12-10), then Claude Opus 5.5, then Codex, then Codex on the OpenAI API key, moving on by itself when a reviewer posts a notice or stays silent. To pick another first reviewer, add `review:gemini`, `review:claude`, `review:codex` or `review:codex-api`. If every reviewer is unavailable the gate blocks with `REVIEWERS_EXHAUSTED`: change the label, or comment the reviewer's trigger alone on its own line (`@aaa-gemini-review review`, `@aaa-claude-review review`, `@codex review`, `@aaa-codex-api review`). The rules are in the aaa-SOP, "Review and fixes". -->

## Validation

List tests and acceptance evidence for this head.

- [ ] Updated `docs/` (or confirmed no documentation change needed)

Risk: <!-- What could break and how to roll back. Required for risky paths (auth, permissions, billing, database migrations, gate config), e.g. "adds a nullable column to orders; no backfill; roll back by dropping it". -->

## Merge

<!-- Only the PR's Owner merges it; aaa-merge refuses otherwise. Merges are done by hand; never turn on auto-merge. Once agency-delivery/gate passes, every conversation is resolved and the branch is up to date with its base, merge with `aaa-merge <number>`: a squash merge pinned to the current head that checks the Owner: line. Never a raw `gh pr merge`, which skips the owner check. -->
