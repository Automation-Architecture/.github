#!/usr/bin/env python3
"""Red-main watcher (GAAA-7819), an extension of Monitor Health.

Since a branch no longer has to be up to date to merge (GAAA-7771), a red run
on a default branch is the only sign that two merges broke each other. This
job reads the latest completed runs on the default branch of every
non-archived repo in the org and keeps ONE Linear card per red repo:

  * a repo goes red     -> one card, in that repo's Linear project, naming each
                           failing workflow's newest run and the commit and PR
                           of the run that started the failure
  * it fails again      -> the same card is updated (a comment too when the set
                           of failing workflows changed); no second card is
                           opened
  * every workflow green -> the card gets a comment and moves to Done

A workflow is red when its newest completed run on the default branch (push or
schedule; cancelled and skipped runs are ignored) failed, timed out or never
started. Workflows that are no longer active are ignored.

The project is the Linear project named like the repo (the convention for code
cards), or the name in `red_main.project_overrides`. When no such project
exists the card goes to the Monitor Health project and says so.

Reuses scripts/monitor_health.py for the GitHub reader, the Linear adapter and
the time helpers. Cards carry the label `red-main` and a hidden state marker.

Exit status: 0 when the watcher did its job, 1 when a read or a Linear write
failed (the other repos are still handled). Monitor Health watches this
workflow (monitor-health/watchlist.json), so a watcher that stops, or turns
red, is reported there.

Docs: docs/red-main-watch.md. Tests: tests/monitor-health/test_red_main_watch.py.
"""
import argparse
import collections
import datetime as dt
import hashlib
import importlib.util
import json
import os
import re
import sys
import time
from pathlib import Path
from urllib.parse import quote

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("monitor_health", HERE / "monitor_health.py")
mh = importlib.util.module_from_spec(_spec)
sys.modules.setdefault("monitor_health", mh)
_spec.loader.exec_module(mh)

ReadError, AlertError, NotFound = mh.ReadError, mh.AlertError, mh.NotFound

DEFAULT_CONFIG = mh.DEFAULT_CONFIG
LABEL = "red-main"
STATE_RE = re.compile(r"<!-- red-main-state ([0-9a-f]+) -->")
RED = frozenset({"failure", "timed_out", "startup_failure"})
GREEN = frozenset({"success", "neutral"})
EVENTS = frozenset({"push", "schedule"})
RUNS_PER_REPO = 100
CARD_PAGE_LIMIT = 40
MAX_LISTED = 10
INFER_MIN = 4


# --------------------------------------------------------------------------
# Reading the org
# --------------------------------------------------------------------------

def list_repos(read, org):
    """Non-archived, enabled repos with their default branch. A short or
    malformed read raises: an empty list must never look like 'all green'."""
    pages = read(f"orgs/{org}/repos?type=all&per_page=100", paginate=True)
    if not isinstance(pages, list) or not pages:
        raise ReadError("repo list returned no page set")
    repos = []
    for page in pages:
        if not isinstance(page, list):
            raise ReadError("repo list page is malformed")
        for item in page:
            if not isinstance(item, dict) or not item.get("name"):
                raise ReadError("repo list item is malformed")
            if item.get("archived") or item.get("disabled"):
                continue
            repos.append({"name": item["name"], "branch": item.get("default_branch") or "main",
                          "private": item.get("private") is not False})
    if not repos:
        raise ReadError("repo list has no active repo")
    return repos


def read_runs(read, org, repo):
    endpoint = (f"repos/{org}/{repo['name']}/actions/runs?branch={quote(repo['branch'], safe='')}"
                f"&status=completed&per_page={RUNS_PER_REPO}")
    data = read(endpoint)
    runs = data.get("workflow_runs") if isinstance(data, dict) else None
    if not isinstance(runs, list):
        raise ReadError(f"GET {endpoint}: malformed answer")
    return [r for r in runs if r.get("event") in EVENTS and r.get("head_branch") == repo["branch"]]


def merge_runs(a, b):
    """Union by run id: a lagging replica can hide runs but never invent them."""
    seen = {r["id"]: r for r in a}
    seen.update({r["id"]: r for r in b})
    return list(seen.values())


def workflow_states(read, org, repo):
    data = read(f"repos/{org}/{repo['name']}/actions/workflows?per_page=100", paginate=False)
    rows = data.get("workflows") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise ReadError(f"workflows of {repo['name']}: malformed answer")
    if data.get("total_count", len(rows)) > len(rows):
        raise ReadError(f"workflows of {repo['name']}: more than one page")
    return {w["id"]: w.get("state") for w in rows}


def evaluate_runs(runs, active=None):
    """Red workflows from a repo's completed default-branch runs.

    Per workflow, newest first, ignoring cancelled/skipped runs. Red when the
    newest counted run is red. `since` is the oldest red run of that streak
    among the runs read. `active` (workflow id -> state) drops workflows that
    are disabled or deleted."""
    by_wf = {}
    for run in runs:
        if run.get("conclusion") in RED or run.get("conclusion") in GREEN:
            by_wf.setdefault(run.get("workflow_id"), []).append(run)
    out = []
    for wid, rows in by_wf.items():
        rows.sort(key=lambda r: (r.get("created_at", ""), r["id"]), reverse=True)
        if rows[0]["conclusion"] not in RED:
            continue
        if active is not None and active.get(wid) != "active":
            continue
        streak = []
        for r in rows:
            if r["conclusion"] in GREEN:
                break
            streak.append(r)
        out.append({"workflow": rows[0].get("name") or str(wid), "latest": rows[0], "since": streak[-1],
                    "streak": len(streak), "truncated": len(streak) == len(rows)})
    out.sort(key=lambda w: w["workflow"])
    return out


def pull_numbers(read, org, repo, sha):
    """PR numbers that contain the commit (push runs). A read failure is not
    fatal for the card: the commit is still named."""
    try:
        data = read(f"repos/{org}/{repo}/commits/{sha}/pulls?per_page=5")
    except ReadError:
        return None
    if not isinstance(data, list):
        return None
    return [p["number"] for p in data if isinstance(p, dict) and isinstance(p.get("number"), int)]


# --------------------------------------------------------------------------
# Card text and state
# --------------------------------------------------------------------------

def encode_state(state):
    return json.dumps(state, sort_keys=True, separators=(",", ":")).encode().hex()


def decode_state(body):
    m = STATE_RE.search(body or "")
    if not m:
        return None
    try:
        state = json.loads(bytes.fromhex(m.group(1)).decode())
    except (ValueError, UnicodeDecodeError):
        return None
    return state if isinstance(state, dict) and state.get("repo") else None


def run_ids(reds):
    return sorted(w["latest"]["id"] for w in reds)


def workflow_names(reds):
    return sorted(w["workflow"] for w in reds)


def inferred_project(rows):
    """The project holding most of the issues that link to a repo, when at
    least INFER_MIN of them are there and no other project ties it."""
    counts = collections.Counter(rows).most_common(2)
    if not counts or counts[0][1] < INFER_MIN or (len(counts) > 1 and counts[1][1] == counts[0][1]):
        return None
    return counts[0][0]


def mask(text, name, who):
    """The text with the repo's name, as a whole word, replaced by `who`."""
    return re.sub(r"(?<![\w.-])" + re.escape(name) + r"(?![\w.-])", who, text)


def shown(repo):
    """How a repo is named in this public repository's Actions logs: by name
    when the repo is public, otherwise by a short hash. Cards (in Linear,
    private) always carry the real name."""
    if not repo.get("private", True):
        return repo["name"]
    return "private-" + hashlib.sha256(repo["name"].encode()).hexdigest()[:10]


def card_title(repo, reds):
    n = len(reds)
    return f"Red default branch: {repo} ({n} failing workflow{'s' if n != 1 else ''})"


def _commit_line(org, repo, run, prs):
    sha = run.get("head_sha") or ""
    text = f"[`{sha[:7]}`](https://github.com/{org}/{repo}/commit/{sha})" if sha else "unknown commit"
    if run.get("event") == "push":
        if prs:
            text += " from " + ", ".join(f"[#{n}](https://github.com/{org}/{repo}/pull/{n})" for n in prs)
        elif prs is None:
            text += " (PR lookup failed)"
        else:
            text += " (no PR: a direct push)"
    else:
        text += " (scheduled run on the branch head)"
    return text


def render_card(org, repo, branch, reds, prs_by_sha, now, run_url, note=""):
    lines = [f"`{org}/{repo}` has a red run on its default branch `{branch}`.", ""]
    if note:
        lines += [note, ""]
    for w in reds[:MAX_LISTED]:
        latest, since = w["latest"], w["since"]
        since_text = f"{'at least ' if w['truncated'] else ''}{since['created_at']}"
        lines.append(f"- **{w['workflow']}**: [{latest.get('conclusion')}]({latest.get('html_url')}) "
                     f"({latest.get('event')}, {latest.get('created_at')}), {w['streak']} red run(s) in a row.")
        lines.append(f"  - Started by [run {since['id']}]({since.get('html_url')}) ({since.get('event')}, {since_text}): "
                     + _commit_line(org, repo, since, prs_by_sha.get(since.get("head_sha"))))
        if latest["id"] != since["id"]:
            lines.append(f"  - Latest run's commit: "
                         + _commit_line(org, repo, latest, prs_by_sha.get(latest.get("head_sha"))))
    if len(reds) > MAX_LISTED:
        lines.append(f"- and {len(reds) - MAX_LISTED} more failing workflows")
    lines += ["", "The card updates when another run fails and closes by itself when no workflow on the branch is red. "
              f"Last checked {mh.iso(now)} by the red-main watcher ({run_url}). Docs: `docs/red-main-watch.md` in `{org}/.github`.",
              "", f"<!-- red-main-state {encode_state({'repo': repo, 'runs': run_ids(reds), 'workflows': workflow_names(reds)})} -->"]
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Linear
# --------------------------------------------------------------------------

class RedMainTracker(mh.LinearTracker):
    """Cards across teams: the project decides the team, so labels and Done
    states are looked up on the card's own team."""

    def open_cards(self):
        query = ("query($label:String!,$after:String){issues(first:50,after:$after,filter:{"
                 "labels:{name:{eq:$label}},state:{type:{nin:[\"completed\",\"canceled\",\"duplicate\"]}},"
                 "creator:{isMe:{eq:true}}}){pageInfo{hasNextPage endCursor}nodes{" + mh.ISSUE_FIELDS + "}}}")
        cards, cursor = [], None
        try:
            for _ in range(CARD_PAGE_LIMIT):
                conn = self.call(query, {"label": LABEL, "after": cursor})["issues"]
                cards += [self._issue(n) for n in conn.get("nodes") or []]
                page = conn.get("pageInfo") or {}
                if not page.get("hasNextPage"):
                    return cards
                cursor = page.get("endCursor")
                if not cursor:
                    raise ReadError("Linear card lookup has another page but no cursor")
        except ReadError:
            raise
        except (AlertError, KeyError, TypeError) as exc:
            raise ReadError(f"Linear card lookup: {exc}") from exc
        raise ReadError("Linear card lookup truncated before the last page")

    def find_project(self, name):
        """(team_id, project_id) of the project with this name, or None."""
        try:
            data = self.call("query($n:String!){projects(first:5,filter:{name:{eqIgnoreCase:$n}}){nodes{id name teams{nodes{id}}}}}",
                             {"n": name})
            for node in data["projects"]["nodes"]:
                teams = (node.get("teams") or {}).get("nodes") or []
                if node.get("name", "").lower() == name.lower() and teams:
                    return teams[0]["id"], node["id"]
        except (AlertError, KeyError, TypeError) as exc:
            raise ReadError(f"Linear project lookup: {exc}") from exc
        return None

    def linked_issue_projects(self, org, repo):
        """(team_id, project_id, project name) of the Linear project of each
        issue whose description links to the repo, newest 50 first."""
        try:
            data = self.call("query($q:String!){issues(first:50,filter:{description:{contains:$q}}){nodes{"
                             "description project{id name teams{nodes{id}}}}}}", {"q": f"{org}/{repo}"})
            nodes = data["issues"]["nodes"]
        except (AlertError, KeyError, TypeError) as exc:
            raise ReadError(f"Linear linked-issue lookup: {exc}") from exc
        out = []
        pattern = re.compile(re.escape(f"{org}/{repo}") + r"(?![\w.-])")
        for node in nodes:
            project = node.get("project") or {}
            teams = (project.get("teams") or {}).get("nodes") or []
            if project.get("id") and teams and pattern.search(node.get("description") or ""):
                out.append((teams[0]["id"], project["id"], project.get("name") or ""))
        return out

    def _team_label_id(self, team_id):
        data = self.call("query($team:String!,$name:String!){team(id:$team){labels(filter:{name:{eq:$name}}){nodes{id}}}}",
                         {"team": team_id, "name": LABEL})
        nodes = ((data.get("team") or {}).get("labels") or {}).get("nodes") or []
        if nodes:
            return nodes[0]["id"]
        made = self.call("mutation($i:IssueLabelCreateInput!){issueLabelCreate(input:$i){success issueLabel{id}}}",
                         {"i": {"name": LABEL, "teamId": team_id, "color": "#b60205"}})
        return self._ok(made, "issueLabelCreate")["issueLabel"]["id"]

    def create_card(self, team_id, project_id, title, body, priority, assignee_id=None):
        fields = {"teamId": team_id, "title": title, "description": body, "priority": priority,
                  "labelIds": [self._team_label_id(team_id)]}
        if project_id:
            fields["projectId"] = project_id
        if assignee_id:
            fields["assigneeId"] = assignee_id
        data = self.call("mutation($i:IssueCreateInput!){issueCreate(input:$i){success issue{" + mh.ISSUE_FIELDS + "}}}",
                         {"i": fields})
        return self._issue(self._ok(data, "issueCreate")["issue"])

    def close(self, issue):
        data = self.call("query($id:String!){issue(id:$id){team{states{nodes{id name type position}}}}}", {"id": issue["id"]})
        state_id = done_state(data["issue"]["team"]["states"]["nodes"])
        self._ok(self.call("mutation($id:String!,$i:IssueUpdateInput!){issueUpdate(id:$id,input:$i){success}}",
                           {"id": issue["id"], "i": {"stateId": state_id}}), "issueUpdate")


def done_state(states):
    """The state a card closes into: the completed state named Done. Every
    team on 28 Dec 2026 had two completed states, and "Verified live" sorts
    before "Done", so the lowest position alone would pick the wrong one."""
    done = sorted((s for s in states if s.get("type") == "completed"), key=lambda s: s.get("position", 0))
    if not done:
        raise AlertError("Linear team has no completed state")
    named = [s for s in done if (s.get("name") or "").strip().lower() == "done"]
    return (named or done)[0]["id"]


class MissingRedMainTracker(mh.MissingTracker):
    """Every call fails, so the run goes red (and Monitor Health says so)."""

    def open_cards(self):
        raise ReadError(self.why)

    def find_project(self, name):
        raise ReadError(self.why)

    def linked_issue_projects(self, org, repo):
        raise ReadError(self.why)

    create_card = mh.MissingTracker.create


def make_tracker(config, env):
    key = env.get("LINEAR_API_KEY", "")
    linear = config.get("linear") or {}
    if not key:
        return MissingRedMainTracker("LINEAR_API_KEY is not set: the red-main watcher cannot write its cards")
    if not linear.get("team_id"):
        return MissingRedMainTracker("the watch list has no linear.team_id")
    return RedMainTracker(mh.linear_caller(key), linear["team_id"], linear.get("project_id"), linear.get("assignee_id"))


# --------------------------------------------------------------------------
# Reconcile
# --------------------------------------------------------------------------

def observe_repo(read, org, repo, sleep=time.sleep, delay=5.0, has_card=False):
    """Red workflows of one repo, with the PRs of the commits to name.

    The runs API is served from replicas that can lag by days, and a lagging
    read can hide runs but never invent them. So a repo is read a second time
    (5 s later, judging the union of the two reads) when it has an active red
    workflow, and also when it has an open card and looks green: one stale read
    must not close a card that the next run would open again. Workflow states
    are read before the sleep, so a red workflow that is disabled costs no
    second read."""
    runs = read_runs(read, org, repo)
    states = None
    reds = evaluate_runs(runs)
    if reds:
        states = workflow_states(read, org, repo)
        reds = evaluate_runs(runs, states)
    if reds or has_card:
        sleep(delay)
        runs = merge_runs(runs, read_runs(read, org, repo))
        if states is None and evaluate_runs(runs):
            states = workflow_states(read, org, repo)
        reds = evaluate_runs(runs, states) if states is not None else evaluate_runs(runs)
    prs = {}
    for w in reds:
        for run in (w["since"], w["latest"]):
            sha = run.get("head_sha")
            if sha and run.get("event") == "push" and sha not in prs:
                prs[sha] = pull_numbers(read, org, repo["name"], sha)
    return reds, prs


def reconcile(config, read, tracker, now, run_url, dry_run, log, sleep=time.sleep):
    org = config["org"]
    rm = config.get("red_main") or {}
    skip = set(rm.get("exclude_repos") or [])
    overrides = rm.get("project_overrides") or {}
    # Projects are inferred only for repos that need a card, once per run.
    linear = config.get("linear") or {}
    errors, opened, updated, closed = [], 0, 0, 0

    repos = [r for r in list_repos(read, org) if r["name"] not in skip]
    cards = {}
    for card in tracker.open_cards():
        state = decode_state(card["body"])
        if state:
            cards.setdefault(state["repo"], []).append((card, state))
    known = {r["name"] for r in repos}
    log(f"red-main watcher at {mh.iso(now)}: {len(repos)} repos, {sum(map(len, cards.values()))} open card(s)")

    def guarded(what, fn, name, who):
        try:
            fn()
        except (ReadError, AlertError) as exc:
            msg = mask(str(exc), name, who)
            errors.append(f"{what}: {msg}")
            log(f"::error::{what}: {msg}")

    for repo in repos:
        name, who = repo["name"], shown(repo)
        try:
            reds, prs = observe_repo(read, org, repo, sleep=sleep, has_card=bool(cards.get(name)))
        except ReadError as exc:
            msg = mask(str(exc), name, who)
            errors.append(f"{who}: {msg}")
            log(f"::error::{who}: {msg}")
            continue
        existing = cards.get(name, [])
        card = min((c for c, _ in existing), key=lambda c: c["created"]) if existing else None
        state = next((s for c, s in existing if c is card), None)
        if reds:
            log(f"{who}: red ({len(reds)} workflow(s))")
            if card is None:
                def create(name=name, repo=repo, reds=reds, prs=prs, who=who):
                    nonlocal opened
                    wanted = overrides.get(name, name)
                    target = tracker.find_project(wanted)
                    note = ""
                    if target is None:
                        linked = inferred_project(tracker.linked_issue_projects(org, name))
                        if linked:
                            target = linked[:2]
                            note = (f"No Linear project is named `{wanted}`. This card is in `{linked[2]}`, which holds "
                                    "most of the Linear issues that link to the repo. Move it if that is wrong.")
                    if target is None:
                        target = (linear.get("team_id"), linear.get("project_id"))
                        note = (f"No Linear project is named `{wanted}`, and no project holds most of the issues that "
                                "link to the repo, so this card is in the Monitor Health project. Move it, or name the "
                                "project in `red_main.project_overrides`.")
                    title = card_title(name, reds)
                    body = render_card(org, name, repo["branch"], reds, prs, now, run_url, note)
                    log(f"{who}: opening card")
                    if not dry_run:
                        tracker.create_card(target[0], target[1], title, body, mh.PRIORITY_HIGH, linear.get("assignee_id"))
                    opened += 1
                guarded(f"{who}: open card", create, name, who)
            elif state.get("runs") != run_ids(reds):
                def update(card=card, name=name, repo=repo, reds=reds, prs=prs, state=state, who=who):
                    nonlocal updated
                    body = render_card(org, name, repo["branch"], reds, prs, now, run_url)
                    # A comment only when the set of failing workflows changes: a
                    # workflow that stays red (an hourly job red for weeks) refreshes
                    # the description without a comment on every run.
                    changed = state.get("workflows") != workflow_names(reds)
                    log(f"{who}: updating {card.get('identifier')}{' (failing set changed)' if changed else ''}")
                    if not dry_run:
                        tracker.update(card, title=card_title(name, reds), body=body)
                        if changed:
                            tracker.comment(card, "The set of failing workflows on the default branch changed. "
                                            "The card above is updated:\n\n"
                                            + "\n".join(f"- {w['workflow']}: {w['latest'].get('html_url')}"
                                                        for w in reds[:MAX_LISTED]))
                    updated += 1
                guarded(f"{who}: update {card.get('identifier')}", update, name, who)
        elif card is not None:
            def close(card=card, name=name, who=who):
                nonlocal closed
                log(f"{who}: green, closing {card.get('identifier')}")
                if not dry_run:
                    tracker.comment(card, f"No workflow is red on the default branch of `{name}` now ({mh.iso(now)}). Closing.")
                    tracker.close(card)
                closed += 1
            guarded(f"{who}: close {card.get('identifier')}", close, name, who)
        # Extra cards for the same repo (a race between two runs): close the newer ones.
        for extra, _ in existing:
            if extra is not card:
                def dup(extra=extra):
                    if not dry_run:
                        tracker.comment(extra, f"Duplicate of {card.get('identifier')}. Closing.")
                        tracker.close(extra)
                guarded(f"{who}: close duplicate {extra.get('identifier')}", dup, name, who)

    for name, rows in cards.items():
        if name in known or name in skip:
            continue
        for card, _ in rows:
            def gone(card=card, name=name):
                log(f"{shown({'name': name})}: not an active repo any more, closing {card.get('identifier')}")
                if not dry_run:
                    tracker.comment(card, f"`{name}` is archived, disabled or gone from the org. Closing.")
                    tracker.close(card)
            guarded(f"{shown({'name': name})}: close card of a repo that is gone", gone, name, shown({"name": name}))

    log(f"red-main watcher: opened {opened}, updated {updated}, closed {closed}, {len(errors)} error(s)")
    return errors


def main(argv=None, *, read=None, tracker=None, now=None, sleep=time.sleep, env=None, out=print):
    env = os.environ if env is None else env
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--config", default=str(DEFAULT_CONFIG))
    args = ap.parse_args(argv)
    config = json.loads(Path(args.config).read_text())
    now = now or dt.datetime.now(dt.timezone.utc)
    dry_run = env.get("DRY_RUN", "").lower() == "true"
    run_url = env.get("RUN_URL", "(local run)")
    if read is None:
        if not env.get("GH_TOKEN"):
            out("::error::GH_TOKEN (AAA_ORG_TOKEN) is not set: the watcher cannot read the org")
            return 1
        read = mh.gh_reader(env["GH_TOKEN"])
    if tracker is None:
        tracker = make_tracker(config, env)
    try:
        errors = reconcile(config, read, tracker, now, run_url, dry_run, out, sleep=sleep)
    except (ReadError, AlertError) as exc:
        out(f"::error::{exc}")
        return 1
    summary = env.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as fh:
            fh.write(f"## Red-main watcher\n\n{len(errors)} error(s)\n\n" + "\n".join(f"- {e}" for e in errors) + "\n")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
