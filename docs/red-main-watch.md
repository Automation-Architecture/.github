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
Workflows that are no longer `active` are ignored. A red result is read again
5 s later and the two reads are merged, because the runs API can serve a list
days old.

Per repo, one Linear card, label `red-main`, created by the `LINEAR_API_KEY` user:

1. **Red, no open card:** a card is opened (priority High). It names each red workflow, the newest failing
   run, and the run that started the streak with its commit and the PR(s) that
   contain it (`no PR: a direct push` for a push with none; a scheduled run names the branch head). It carries
   run, commit and PR links only: no titles, logs or messages.
2. **Red again with a different set of failing runs:** the same card is updated and gets a comment. No second card.
3. **Nothing red:** the card gets a comment and moves to the team's first Done state.
4. A card whose repo is archived, disabled or gone from the org is closed too.

The state (repo and failing run ids) is a hex marker at the end of the card
description, like Monitor Health's. Only open cards created by the key's user are read.

## Which project

The Linear project named like the repo. `red_main.project_overrides` maps a repo
to a differently named project. The card goes to that project's first team. If no
project has that name, the card goes to the Monitor Health project (aaa-devops)
and says so in its first lines; move it, or add an override.
`red_main.exclude_repos` lists repos never watched.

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
- Long-red scheduled workflows count, so the first run opens a card for each repo that is red today.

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
