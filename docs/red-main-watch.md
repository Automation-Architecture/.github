# Red-main watcher

GAAA-7819. An extension of [Monitor Health](monitor-health.md). Since a branch no
longer has to be up to date to merge (GAAA-7771), a red run on a default branch
is the only sign that two merges broke each other. This job makes someone hear
about it.

| File | Purpose |
|---|---|
| `.github/workflows/red-main-watch.yml` | every 10 minutes (`:07, :17 ... :57`), manual dispatch with `dry_run` |
| `scripts/red_main_watch.py` | reads the org, keeps the cards (imports `scripts/monitor_health.py` for the GitHub reader and Linear adapter) |
| `monitor-health/watchlist.json` | `red_main` block (project overrides, excluded repos); Linear team, project and assignee come from `linear` |
| `tests/monitor-health/test_red_main_watch.py` | offline suite, run by `monitor-health-tests.yml` |

## What it does

For every non-archived, enabled repo in the org it reads the last 100 completed
runs on the default branch, keeps `push` and `schedule` runs, and takes the
newest run of each workflow (cancelled and skipped runs are ignored). A
workflow is **red** when that run is `failure`, `timed_out` or `startup_failure`.
Workflows that are no longer `active` are ignored (their state is read before
anything else, so a disabled red workflow costs no second read). The runs API can
serve a list days old, which hides runs but never invents them, so a repo is read
again 5 s later and the two reads are merged when it has an active red workflow,
and also when it has an open card but looks green: one stale read must not close
a card that the next pass would open again.

Per repo, one Linear card, label `red-main`, created by the `LINEAR_API_KEY` user:

1. **Red, no open card:** a card is opened (priority High). It names each red workflow, the newest failing
   run, and the run that started the streak with its commit and the PR(s) that
   contain it (`no PR: a direct push` for a push with none; a scheduled run names the branch head). It carries
   run, commit and PR links only: no titles, logs or messages.
2. **Red again:** the same card is updated, never a second card. When a new run of the same workflows failed,
   only the description is refreshed (an hourly job that stays red does not comment every hour). When the set of
   failing workflows changed, the card also gets a comment listing them.
3. **Nothing red:** the card gets a comment and moves to the team's state named Done (every team also has a
   "Verified live" completed state, ordered before Done, which the watcher does not use).
4. A card whose repo is archived, disabled or gone from the org is closed too.

The state (repo, failing run ids and failing workflow names) is a hex marker at the end of the card
description, like Monitor Health's. Only open cards created by the key's user are read.

## Which project

In this order, looked up only when a card is opened:

1. `red_main.project_overrides` maps a repo to a differently named project.
2. The Linear project named like the repo (the rule for code cards). On 28 Dec 2026, 52 of the org's 121
   non-archived repos had one.
3. Otherwise, the project that holds most of the newest 50 Linear issues whose description links to the repo
   (`Automation-Architecture/<repo>`, not a longer name that starts the same way), when at least 4 of them are
   there and no other project has as many. The card says which project it chose and why.
4. Otherwise the Monitor Health project (aaa-devops). The card says so in its first lines; move it, or add an
   override.

The card goes to the chosen project's first team. `red_main.exclude_repos` lists repos never watched.
This repository is public, so keep `project_overrides` free of private repo names; rule 3 exists so that the
map can stay empty.

## Public logs

This repository is public, and so are its Actions logs. The watcher names a public repo in its logs, errors
and run summary, and a private one only as `private-` and a 10-character hash of its name. The Linear cards are
private and carry the full name. To find which repo a hash is, run
`printf %s <repo> | shasum -a 256 | cut -c1-10` for the candidate.

## Failure behaviour

A read that fails for one repo is logged and counted; the other repos are still
handled; the repo's existing card is left as it is; the run exits 1. A failed
Linear write does the same. A missing `LINEAR_API_KEY` or `AAA_ORG_TOKEN` exits 1.
An empty or malformed repo list is an error, never "all green".

## Who watches the watcher

`monitor-health/watchlist.json` lists `red-main-watch.yml`: Monitor Health
raises a finding when its newest scheduled run is over 2 hours old, red, or
when fewer than 48 scheduled runs were created in 24 hours (144 are scheduled).
Monitor Health is itself cross-watched by the Dashboard Watchdog and sends a
Monday heartbeat. A red run of the watcher is a failed scheduled run, so it
is reported the same way.

## Limits

- GitHub drops some cron runs (see "Hosting choice" in `monitor-health.md`; 56% to 100% delivery at short cadences). A card
  appears within 30 minutes on a normal day, not on every day.
- It reads Actions run metadata only. The cards are in Linear, not in a GitHub issue.
- Within the 100 runs read, "started by" may be a lower bound; the card then says "at least".
- Long-red scheduled workflows count, so the first run opens a card for each repo that is red today. A read
  of the live org on 28 Dec 2026 found 8 such repos. Some already have a card of their own; the watcher does
  not look for those.
- One pass reads every repo in turn: the repo list, one runs read per repo, then a workflow list for each
  repo that looks red, a second runs read for each red repo and each repo with an open card, and one PR lookup
  per push commit named. For 121 repos that is over 121 reads
  a pass, so over 700 an hour on `AAA_ORG_TOKEN` at the 10-minute cadence. A pass took 205 seconds when run
  from the Mac mini on 28 Dec 2026.

## Operating it

```bash
R=Automation-Architecture/.github
gh workflow run red-main-watch.yml -R $R -f dry_run=true     # logs the cards it would open
gh workflow run red-main-watch.yml -R $R                     # real run
python3 -m unittest discover -s tests/monitor-health -v
```

Rollback: `gh workflow disable red-main-watch.yml -R Automation-Architecture/.github`
(then close the open `red-main` cards by hand, or re-enable and let it close them), or revert the PR
and remove its watch-list entry (the revert does both).
