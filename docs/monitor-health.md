# Monitor Health reconciler

GAAA-3937. One hourly job that alerts when an org monitor is failed, missing or
under-running, when the delivery gate is unhealthy or serves a stale policy,
and when an open PR has been held by `CODEX_*` gate blockers for too long. It
exists because, in the 2026-10-07 audit (GAAA-967), no org monitor alerted on
its own failure: two were red 7/7 days unnoticed, GitHub dropped about half of
the 10-minute doc sweep's runs, and a missing Codex review blocked silently.

| File | Purpose |
|---|---|
| `.github/workflows/monitor-health.yml` | hourly at :23, plus Monday 13:41 UTC heartbeat |
| `scripts/monitor_health.py` | collection, evaluation, alerting (stdlib + `gh`) |
| `monitor-health/watchlist.json` | what is watched: window, floor, owner, reason per entry |
| `.github/workflows/monitor-health-canary.yml` | hourly no-op: forced-failure target and a direct measure of schedule delivery |
| `tests/monitor-health/` | offline suite (`python3 -m unittest discover -s tests/monitor-health -v`), run by `monitor-health-tests.yml` |
| `docs/monitor-health-forced-failure-test.md` | the forced-failure test runbook (not yet run) |
| `docs/red-main-watch.md` | the red-main watcher (GAAA-7819): an extension that files one Linear card per repo whose default branch is red, every 10 minutes, and is on this watch list |

## What it asserts

For each workflow in the watch list (scheduled runs only, `event=schedule`):

1. **state** is `active` (`disabled_manually` / `disabled_inactivity` stop a cron with no red run at all);
2. **newest scheduled run** is younger than `window_hours`;
3. **newest completed scheduled run** concluded `success` (an in-progress newer run does not hide an older failure);
4. **scheduled runs created in the last 24h** >= `min_runs_24h` when that is above 0.

Bootstrap: within one window of the workflow's `created_at`/`updated_at`
(these move when a workflow is added, enabled/disabled or its file changes) a
missing or old run is not reported, and within 24h the count floor is not
asserted.

Stale reads: the Actions runs API is served from replicas that can lag by
days. On 2026-10-07 about 1 read in 25 to 60 returned a list as it stood
about 3 days earlier (`total_count` 350 vs 369). Any failing workflow result is therefore
re-read up to twice, 5 s apart, keeping the union of runs and the highest
count (a lagging replica can hide runs but never invent them).

**Gate** (`gate_health`): `/health` answers 200 with `status: ok`, and its
`policyRevision` equals `revision` in `aaa-pr-bot@main:gate/policy/gate-policy.json`.
A mismatch is reported only after `deploy_grace_hours` (6) since the last
commit to that file, so a normal merge-then-deploy is quiet.

**Aged Codex blockers** (`codex_blockers`). The source is the newest
`agency-delivery/gate` check run, created by the `agency-delivery-gate` App, on
each open PR's current head. Its `output.summary` lists blockers as
``- `CODE`: message`` lines. A PR is reported when that run is not a success,
lists at least one `CODEX_*` code, and the head is older than `max_age_hours`
(6). The head's age is the earliest `started_at` of any check run on the head
SHA, falling back to the PR's creation. GitHub exposes no push time, and the
gate updates its own run in place, so the gate run's timestamps only show when
it last evaluated. An aged head with no gate check run at all is reported as
`gate_check_missing`, which means the gate is not evaluating. PRs that the pull API shows as closed (the search index lags), drafts, `rmbc`
(an approved gate exception) and PRs labelled `hold`, `on-hold`,
`do-not-merge`, `do not merge` or `blocked` are skipped. The PR list comes from
the search API (`org:Automation-Architecture is:pr is:open archived:false`)
with the same completeness checks as `scripts/rollout_monitor.py`.

## Alerts

- **Linear issue** (Brad, 2026-10-29: Linear, never GitHub issues): one
  rolling issue labelled `monitor-health` in team Devops Grok Agents, project
  aaa-devops, assigned to Engineer (`linear` in the watch list). It is created
  when problems appear. When the set of problems changes, the issue gets a
  comment listing new and resolved items. When the set is unchanged, only the
  description is refreshed (no comment, no Slack). It moves to Done with a
  comment when all is clear. Its state is kept in a hidden marker at the end
  of the description, hex-encoded because Linear escapes Markdown characters
  in descriptions. Only open issues created by the `LINEAR_API_KEY` user are
  read. The key is the `LINEAR_API_KEY` repository secret of this repository
  (1Password `aaa-APIs` / `Linear`); the label is created on first use.
- **Slack** (#dev-ops, channel `C09DNFPLSJ1`, `slack_channel` in the watch
  list), posted by the **AAA Alerts** bot (`slack/aaa-alerts`) through
  `chat.postMessage` with the `SLACK_ALERTS_BOT_TOKEN` repository secret
  (1Password `aaa-APIs` / `Slack Bot - AAA Alerts`). Posts are sent when the
  issue is created, changes or closes. Delivery means `ok: true`; anything
  else turns the run red after the issue has been written. If the secret is
  unset, the run logs a warning and the issue says it is the only channel.
- **Delivery guarantees**: the two channels are independent. If the Linear
  issue cannot be read (including a missing `LINEAR_API_KEY`), Slack still gets this run's findings and the run goes
  red. A state change is written with `slack_pending: true` and cleared only
  after Slack answers `ok: true` (one retry 5 s later). A failed post is re-sent by
  the next run, and a failed all-clear post leaves the issue open until it is
  delivered.
- **Incomplete scans**: when any read fails, problems that were open before
  and were not seen this run are kept (marked "not re-checked") rather than
  announced as resolved.
- **Weekly heartbeat**: on Monday at 13:41 UTC (or on dispatch with
  `heartbeat=true`), one message saying the reconciler is alive and how many
  problems are open. It goes to Slack, or as a comment on a Linear issue
  labelled `monitor-health-heartbeat` while Slack is unset.
- **Run colour**: findings keep the run green. Every GitHub read is retried
  up to 4 times (2, 4, 8 s) on a 5xx or timeout. On 2026-10-07 the check-runs
  endpoint answered HTTP 500 for 11 PRs for a few minutes. A read that still
  fails becomes part of a single `read_error` finding (one key, so a burst
  of 5xx changes the alert once), the alerts are still attempted, and then the run
  exits 1. A failed alert delivery also exits 1. Nothing is swallowed.

The findings now live in Linear (private), not in an issue in this public
repository. Run summaries and logs here still name private repositories and
workflow files, with no titles, logs or secret material.

## Owners, age, and escalation (GAAA-7660)

The rolling issue stays assigned to Engineer. Brad's rule is that every Linear
issue goes to Engineer, and that assignee is the `linear.assignee_id` in the
watch list. Each finding names a different owner: a person or a team role, never
the generic Engineer. The owner is who acts on that failing job.

| Owner | What they own | Why this name |
|---|---|---|
| Brad Wilcox | Every `.github` workflow, `gate_health`, `codex_blockers`, `aaa-pr-bot` `stale-pr-sweep.yml`, `aaa-hooks` `nightly-main.yml`, and the reconciler's own `read_error` | Accountable `.github` repository owner (`docs/rollout-monitor.md`, confirmed 2026-10-02). The gate, the Codex sweep, and the delivery CLI are that control plane. |
| DevOps | `aaa-internal-dashboard` (`daily-pr-audit.yml`, `workflow-heartbeat.yml`) and `invoice-tracker` `backup-turso.yml` | Internal ops surfaces on the DevOps lane (Linear project aaa-devops). |
| Client Agent | `aaa-client-dashboard`, `ptg-content-generator`, `opportunity-builder`, `au-group`, `fas-portal` | Linear team Client Agent Grok Team (GPM) owns client product work. |
| AIOS | `aios-cdp`, `aios-signals-app`, `aios-iq-app` | Linear team AIOS Agent Grok Team. |
| Roof Data | `roofdata` `nightly-main.yml` | Linear team Roof Data Team. |
| Founder | `thu-tides-ig` (`ingest.yml`, `freshness.yml`) | Linear team Founder Grok Team owns Thu Tides. |

`owners` in the watch list maps a person to a Linear user id. A card opened for
an aged finding is assigned to that user. A role with no id is still named in
the card title and is left unassigned rather than assigned to Engineer.

**First seen.** Each finding key stores `first_seen` (UTC, `YYYY-MM-DDTHH:MM:SSZ`)
inside the hidden state marker, next to the key, message, and owner. The next
run keeps that timestamp. A key that was not in the marker starts at the current
run. Age is how long the finding has been open, not the age of the workflow run
already described in the message. The bullet shows it as
`(owner: Brad Wilcox, age 2d 2h since 2026-12-09T11:00:00Z)`.

**48 hours.** When any finding that is not marked `accepted` or `closed` is
older than 48 hours, the rolling issue's Linear priority is set to High (2).
Otherwise the reconciler sets Medium (3). The description says which of the two
it applied. A refresh that does not change the set of keys still updates the
priority, because a finding can cross 48 hours between runs.

**7 days.** A finding older than 7 days must point at a named owner card, or
its watch-list entry (or a previous run) must mark it `accepted` or `closed`.
The bullet says `>7d: needs a named owner card, or mark accepted or closed`
until one of those is true. `disposition` on a watch-list entry applies to
every finding that entry produces. Set it to `accepted` or `closed` when the
failure is known and should stop escalating. An `owner_card` on the entry
(a Linear identifier) points the finding at a card that was opened by hand.

**Dedup.** Before opening a card, the reconciler loads every issue labelled
`monitor-health-owner` (not `monitor-health`, so it cannot be mistaken for the
rolling issue), paging past the first 50. Each card's description ends with
`<!-- monitor-health-owner-key:<hex> -->`, where `<hex>` is the finding key
encoded the same way as the rolling state marker. The match is that whole
token, so Linear escaping `_` `[]` `*` cannot hide it and `repo#1` does not
match `repo#10`. An open match is linked (`GAAA-1234`) and no second card is
opened. The link is read again every run: when that card is completed or
canceled at or after the finding's `first_seen` (using `completedAt`,
`canceledAt`, then `updatedAt` or `createdAt`), the finding is marked `closed`
and stops holding the rolling issue at High. A closed card from before
`first_seen` is an earlier incident and does not settle a recurrence. When
nothing matches this incident and the finding is past 7 days, one card is
opened, titled `Monitor Health owner: <owner> — <subject>`, assigned from
`owners` when the name is listed there. Carried-forward findings (a read
failed, so last run's row is kept) are assigned from `owners` again before
that card is opened. A failed lookup does not open a card and fails the run
after the rolling issue is updated. An all-clear run does not look cards up.
A dry run renders the owner, the age, and the priority line, and writes nothing.

Slack posting is unchanged: #dev-ops already receives the finding set when it
changes. Those lines include the owner and the age.

## Who watches the watcher

- `aaa-client-dashboard` `dashboard-watchdog.yml` (daily, 15:00 UTC; companion
  PR, GAAA-3937) requires this workflow's newest scheduled run to be under 6 h
  old and successful, and posts to #dev-ops when it is not. The reconciler
  watches the watchdog back.
- The weekly heartbeat: a Monday without one means the reconciler is down.

## Hosting choice (2026-10-07)

GitHub Actions, in this repository, not a Cloudflare cron Worker. The Worker
would avoid GitHub's cron, but it is materially harder to run safely today:

- **Credentials.** The Worker would need a GitHub credential with
  `actions:read` and `checks:read` on every repository plus `issues:write`.
  The gate's App (`agency-delivery-gate`) has checks write and
  contents/issues/pull_requests read, with no `actions` access and no issue
  writes, so reusing it means widening the gate's own
  private key (an org-owner approval). The alternative is a new App or PAT
  that only Brad can provision. The Slack webhook value would also have to be
  pasted into the Worker by Brad. Here, `AAA_ORG_TOKEN` and `GITHUB_TOKEN`
  already exist. Only the Slack secret is missing, and the issue fallback
  works without it.
- **Cron loss is small at this cadence.** Over 2026-09-30 to 10-07, GitHub
  delivered 154/168 hourly `rollout-monitor` runs: 22 to 24 a day on 6 of 7 days, 13 on 10-03. The
  heavy loss is at 10-minute cadence (80-81 of 144/day). An hourly run at :23
  that misses one hour costs one hour of latency, and the cross-watch and
  heartbeat catch a reconciler that stops.
- **Portability.** The evaluation is pure functions over JSON with injected
  readers. Moving it to a Worker later means re-hosting the same logic on
  `fetch`, plus the credentials above.

The trade-off is that a total GitHub Actions outage silences this reconciler
and the watchdog together. During such an outage every watched workflow is
also down, and the gap shows as a missed Monday heartbeat. Moving to a Worker
is the follow-up if that is not acceptable.

## Operating it

Deploy = merge (Actions picks up new workflow files on the default branch;
`.github` is public, so minutes are free). Then verify:

```bash
R=Automation-Architecture/.github
gh workflow list -R $R --all | grep -i 'monitor health'          # both active
gh workflow run monitor-health.yml -R $R -f dry_run=true          # report only
gh run list -R $R -w monitor-health.yml -L 1 --json databaseId,status,conclusion
gh run view <id> -R $R --log | grep -E 'Monitor Health at|alert plan|::'
gh workflow run monitor-health.yml -R $R                          # real run: opens the Linear issue
# then find it in Linear: label monitor-health, project aaa-devops
```

Expected on 2026-10-07's state: 5 findings (`daily-pr-audit` and
`workflow-heartbeat` red until the aaa-internal-dashboard secrets are set,
which was done on 2026-10-07; `au-group` `smoke-e2e` and `fas-portal`
`signin-e2e` red, `dashboard-watchdog` disabled until it is re-enabled).
Each is a real problem.

Slack: the AAA Alerts bot's token is set from 1Password by the agent
(`op read 'op://aaa-APIs/Slack Bot - AAA Alerts/credential'` piped into
`gh secret set SLACK_ALERTS_BOT_TOKEN -R Automation-Architecture/.github`,
never echoed). A new channel needs no human step: the bot joins a public
channel with `conversations.join`. Prove delivery by dispatching with
`heartbeat=true` and reading #dev-ops.

Rollback: `gh workflow disable monitor-health.yml -R Automation-Architecture/.github`
(and `monitor-health-canary.yml`). That is reversible with `enable`, and
nothing else reads its output. To remove it, revert the PR. The watchdog then
reports `monitor-health.yml` as not found (a notice) once the file is gone.

Changing the watch list: edit `monitor-health/watchlist.json` in a PR. Windows
and floors come from history, so read the runs before choosing a number:

```bash
gh api "repos/Automation-Architecture/<repo>/actions/workflows/<file>/runs?event=schedule&created=>=<7 days ago>&per_page=100" --paginate --jq '.workflow_runs[].created_at'
```

Snapshot producers (GAAA-3937 question, before any reaper retirement): the
two families the stale-snapshot reaper handles were produced by Claude Code
scheduled agents running as `web3sea`, not by GitHub workflows. The
sprint-progress sync PR body says "Triggered by the scheduled 6h dashboard
sync agent". The last ones were LKID#308 on 2026-08-21 (sprint-progress) and
LKID#309 on 2026-08-24 (husser board sweep). They are not idempotent: each
run made a dated branch and a new PR. This reconciler cannot watch them. Find
where they are scheduled (claude.ai routines or another machine) before
retiring the reaper.
