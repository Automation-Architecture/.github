"""Offline tests for scripts/red_main_watch.py (GAAA-7819).

Fake GitHub reads, a fake Linear tracker, a fixed clock. No token, no network.

    python3 -m unittest discover -s tests/monitor-health -v
"""
import datetime as dt
import importlib.util
import json
import pathlib
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("red_main_watch", ROOT / "scripts" / "red_main_watch.py")
rm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rm)
mh = rm.mh

ORG = "acme"
NOW = dt.datetime(2026, 12, 27, 12, 0, tzinfo=dt.timezone.utc)
CONFIG = {"org": ORG, "linear": {"team_id": "T-ops", "project_id": "P-ops", "assignee_id": "U-eng"},
          "red_main": {"project_overrides": {"special": "Other name"}, "exclude_repos": ["skipme"]}}


def run(id_, wf, conclusion, minutes_ago, event="push", sha=None, name=None, branch="main"):
    return {"id": id_, "workflow_id": wf, "name": name or f"wf{wf}", "conclusion": conclusion,
            "event": event, "head_branch": branch, "head_sha": sha or f"{id_:040x}",
            "created_at": mh.iso(NOW - dt.timedelta(minutes=minutes_ago)),
            "html_url": f"https://github.com/{ORG}/r/actions/runs/{id_}"}


class FakeGitHub:
    def __init__(self, repos, runs, workflows=None, pulls=None):
        self.repos, self.runs, self.pulls = repos, runs, pulls or {}
        self.workflows = workflows or {}
        self.fail = set()
        self.calls = []

    def __call__(self, endpoint, paginate=False):
        self.calls.append(endpoint)
        if endpoint.startswith(f"orgs/{ORG}/repos"):
            return [self.repos]
        parts = endpoint.split("?")[0].split("/")
        repo = parts[2]
        if repo in self.fail:
            raise mh.ReadError(f"GET {endpoint}: HTTP 502")
        if parts[3:5] == ["actions", "runs"]:
            return {"workflow_runs": self.runs.get(repo, [])}
        if parts[3:5] == ["actions", "workflows"]:
            rows = self.workflows.get(repo)
            if rows is None:
                rows = {r["workflow_id"]: "active" for r in self.runs.get(repo, [])}
            return {"total_count": len(rows), "workflows": [{"id": k, "state": v} for k, v in rows.items()]}
        if parts[3] == "commits":
            return [{"number": n} for n in self.pulls.get(parts[4], [])]
        raise AssertionError(f"unexpected read {endpoint}")


class FakeTracker:
    def __init__(self, cards=None, projects=None, linked=None):
        self.cards = list(cards or [])
        self.projects = projects if projects is not None else {}
        self.linked = linked or {}
        self.created, self.updated, self.comments, self.closed = [], [], [], []

    def open_cards(self):
        return [c for c in self.cards if c["id"] not in self.closed]

    def find_project(self, name):
        return self.projects.get(name)

    def linked_issue_projects(self, org, repo):
        return self.linked.get(repo, [])

    def create_card(self, team_id, project_id, title, body, priority, assignee_id=None):
        card = {"id": f"id{len(self.created)}", "identifier": f"GAAA-{900 + len(self.created)}", "url": "u",
                "body": body, "created": "2026-12-27T00:00:00Z"}
        self.created.append({"team": team_id, "project": project_id, "title": title, "body": body,
                             "priority": priority, "assignee": assignee_id})
        self.cards.append(card)
        return card

    def update(self, card, title=None, body=None, priority=None):
        self.updated.append((card["id"], title, body))

    def comment(self, card, body):
        self.comments.append((card["id"], body))

    def close(self, card):
        self.closed.append(card["id"])


def repo(name, branch="main", archived=False, private=True):
    return {"name": name, "default_branch": branch, "archived": archived, "private": private}


def go(gh, tracker, dry=False):
    logs = []
    errors = rm.reconcile(CONFIG, gh, tracker, NOW, "https://run", dry, logs.append, sleep=lambda s: None)
    return errors, logs


class EvaluateRuns(unittest.TestCase):
    def test_green_when_newest_run_passes(self):
        self.assertEqual(rm.evaluate_runs([run(1, 1, "failure", 90), run(2, 1, "success", 30)]), [])

    def test_red_names_streak_start_and_latest(self):
        reds = rm.evaluate_runs([run(1, 1, "success", 200), run(2, 1, "failure", 100),
                                 run(3, 1, "failure", 50), run(4, 1, "failure", 10)])
        self.assertEqual(len(reds), 1)
        self.assertEqual((reds[0]["latest"]["id"], reds[0]["since"]["id"], reds[0]["streak"]), (4, 2, 3))
        self.assertFalse(reds[0]["truncated"])

    def test_cancelled_and_skipped_are_ignored(self):
        self.assertEqual(rm.evaluate_runs([run(1, 1, "success", 60), run(2, 1, "cancelled", 10), run(3, 1, "skipped", 5)]), [])
        reds = rm.evaluate_runs([run(1, 1, "failure", 60), run(2, 1, "cancelled", 10)])
        self.assertEqual(reds[0]["latest"]["id"], 1)

    def test_timed_out_and_startup_failure_are_red(self):
        self.assertEqual(len(rm.evaluate_runs([run(1, 1, "timed_out", 5), run(2, 2, "startup_failure", 5)])), 2)

    def test_inactive_workflow_is_dropped(self):
        self.assertEqual(rm.evaluate_runs([run(1, 1, "failure", 5)], {1: "disabled_manually"}), [])
        self.assertEqual(rm.evaluate_runs([run(1, 1, "failure", 5)], {}), [])

    def test_streak_through_all_runs_is_truncated(self):
        self.assertTrue(rm.evaluate_runs([run(1, 1, "failure", 5)])[0]["truncated"])

    def test_other_branch_and_events_are_not_read(self):
        gh = FakeGitHub([repo("a")], {"a": [run(1, 1, "failure", 5, event="pull_request"),
                                             run(2, 1, "failure", 5, branch="feature"),
                                             run(3, 1, "failure", 5, event="workflow_dispatch")]})
        self.assertEqual(rm.read_runs(gh, ORG, {"name": "a", "branch": "main"}), [])


class Reconcile(unittest.TestCase):
    def test_red_push_opens_one_card_naming_run_commit_and_pr(self):
        sha = "ab" * 20
        gh = FakeGitHub([repo("app")], {"app": [run(7, 1, "failure", 10, sha=sha, name="CI")]}, pulls={sha: [42]})
        tr = FakeTracker(projects={"app": ("T-app", "P-app")})
        errors, _ = go(gh, tr)
        self.assertEqual(errors, [])
        self.assertEqual(len(tr.created), 1)
        card = tr.created[0]
        self.assertEqual((card["team"], card["project"]), ("T-app", "P-app"))
        self.assertIn("app", card["title"])
        for needle in ("actions/runs/7", sha[:7], f"commit/{sha}", "pull/42", "**CI**"):
            self.assertIn(needle, card["body"])
        self.assertEqual(rm.decode_state(card["body"]), {"repo": "app", "runs": [7], "workflows": ["CI"]})

    def test_scheduled_red_run_names_the_branch_head(self):
        gh = FakeGitHub([repo("app")], {"app": [run(7, 1, "failure", 10, event="schedule")]})
        tr = FakeTracker(projects={"app": ("T", "P")})
        go(gh, tr)
        self.assertIn("scheduled run", tr.created[0]["body"])

    def test_direct_push_says_no_pr(self):
        gh = FakeGitHub([repo("app")], {"app": [run(7, 1, "failure", 10)]})
        tr = FakeTracker(projects={"app": ("T", "P")})
        go(gh, tr)
        self.assertIn("direct push", tr.created[0]["body"])

    def test_missing_project_falls_back_and_says_so(self):
        gh = FakeGitHub([repo("app")], {"app": [run(7, 1, "failure", 10)]})
        tr = FakeTracker()
        go(gh, tr)
        self.assertEqual((tr.created[0]["team"], tr.created[0]["project"]), ("T-ops", "P-ops"))
        self.assertIn("No Linear project is named `app`", tr.created[0]["body"])
        self.assertEqual(tr.created[0]["assignee"], "U-eng")

    def test_project_is_inferred_from_issues_that_link_to_the_repo(self):
        gh = FakeGitHub([repo("app")], {"app": [run(7, 1, "failure", 10)]})
        rows = [("T-a", "P-a", "alpha")] * 4 + [("T-b", "P-b", "beta")] * 2
        tr = FakeTracker(linked={"app": rows})
        go(gh, tr)
        self.assertEqual((tr.created[0]["team"], tr.created[0]["project"]), ("T-a", "P-a"))
        self.assertIn("This card is in `alpha`", tr.created[0]["body"])

    def test_weak_or_tied_link_evidence_falls_back(self):
        for rows in ([("T-a", "P-a", "alpha")] * 3,
                     [("T-a", "P-a", "alpha")] * 4 + [("T-b", "P-b", "beta")] * 4):
            gh = FakeGitHub([repo("app")], {"app": [run(7, 1, "failure", 10)]})
            tr = FakeTracker(linked={"app": rows})
            go(gh, tr)
            self.assertEqual(tr.created[0]["project"], "P-ops")
            self.assertIn("Monitor Health project", tr.created[0]["body"])

    def test_a_same_named_project_wins_over_link_evidence(self):
        gh = FakeGitHub([repo("app")], {"app": [run(7, 1, "failure", 10)]})
        tr = FakeTracker(projects={"app": ("T-app", "P-app")}, linked={"app": [("T-a", "P-a", "alpha")] * 9})
        go(gh, tr)
        self.assertEqual(tr.created[0]["project"], "P-app")

    def test_project_override_is_used(self):
        gh = FakeGitHub([repo("special")], {"special": [run(7, 1, "failure", 10)]})
        tr = FakeTracker(projects={"Other name": ("T-x", "P-x")})
        go(gh, tr)
        self.assertEqual(tr.created[0]["project"], "P-x")

    def test_second_run_in_a_pass_does_not_open_another_card(self):
        gh = FakeGitHub([repo("app")], {"app": [run(7, 1, "failure", 10)]})
        tr = FakeTracker(projects={"app": ("T", "P")})
        go(gh, tr)
        go(gh, tr)
        self.assertEqual(len(tr.created), 1)
        self.assertEqual(tr.updated, [])

    def test_same_workflow_failing_again_updates_the_card_without_a_comment(self):
        gh = FakeGitHub([repo("app")], {"app": [run(7, 1, "failure", 10)]})
        tr = FakeTracker(projects={"app": ("T", "P")})
        go(gh, tr)
        tr.cards[0]["body"] = tr.created[0]["body"]
        gh.runs["app"].append(run(8, 1, "failure", 2))
        go(gh, tr)
        self.assertEqual(len(tr.created), 1)
        self.assertEqual(len(tr.updated), 1)
        self.assertIn("actions/runs/8", tr.updated[0][2])
        self.assertEqual(tr.comments, [])

    def test_a_new_failing_workflow_updates_the_card_and_comments(self):
        gh = FakeGitHub([repo("app")], {"app": [run(7, 1, "failure", 10)]})
        tr = FakeTracker(projects={"app": ("T", "P")})
        go(gh, tr)
        gh.runs["app"].append(run(8, 2, "failure", 2))
        go(gh, tr)
        self.assertEqual(len(tr.created), 1)
        self.assertEqual(len(tr.updated), 1)
        self.assertIn("actions/runs/8", tr.updated[0][2])
        self.assertEqual(len(tr.comments), 1)
        self.assertIn("wf2", tr.comments[0][1])

    def test_green_closes_the_card_with_a_comment(self):
        gh = FakeGitHub([repo("app")], {"app": [run(7, 1, "failure", 10)]})
        tr = FakeTracker(projects={"app": ("T", "P")})
        go(gh, tr)
        gh.runs["app"].append(run(9, 1, "success", 1))
        go(gh, tr)
        self.assertEqual(tr.closed, ["id0"])
        self.assertEqual(len(tr.comments), 1)

    def test_a_still_red_workflow_keeps_the_card_open(self):
        gh = FakeGitHub([repo("app")], {"app": [run(7, 1, "failure", 10), run(8, 2, "failure", 9)]})
        tr = FakeTracker(projects={"app": ("T", "P")})
        go(gh, tr)
        gh.runs["app"].append(run(9, 1, "success", 1))
        go(gh, tr)
        self.assertEqual(tr.closed, [])
        self.assertEqual(len(tr.updated), 1)

    def test_green_repo_without_card_writes_nothing(self):
        gh = FakeGitHub([repo("app")], {"app": [run(1, 1, "success", 5)]})
        tr = FakeTracker()
        go(gh, tr)
        self.assertEqual((tr.created, tr.updated, tr.closed), ([], [], []))

    def test_archived_and_excluded_repos_are_not_read(self):
        gh = FakeGitHub([repo("old", archived=True), repo("skipme"), repo("app")], {"old": [run(1, 1, "failure", 5)],
                        "skipme": [run(2, 1, "failure", 5)], "app": [run(3, 1, "success", 5)]})
        go(gh, FakeTracker())
        self.assertFalse(any("/old/" in c or "/skipme/" in c for c in gh.calls))

    def test_card_of_an_archived_repo_is_closed(self):
        card = {"id": "c1", "identifier": "GAAA-1", "url": "", "created": "x",
                "body": "<!-- red-main-state %s -->" % rm.encode_state({"repo": "old", "runs": [1]})}
        gh = FakeGitHub([repo("old", archived=True), repo("app")], {"app": [run(3, 1, "success", 5)]})
        tr = FakeTracker(cards=[card])
        go(gh, tr)
        self.assertEqual(tr.closed, ["c1"])

    def test_read_error_in_one_repo_does_not_stop_the_others_and_keeps_its_card(self):
        card = {"id": "c1", "identifier": "GAAA-1", "url": "", "created": "x",
                "body": "<!-- red-main-state %s -->" % rm.encode_state({"repo": "bad", "runs": [1]})}
        gh = FakeGitHub([repo("bad"), repo("app")], {"bad": [], "app": [run(7, 1, "failure", 10)]})
        gh.fail.add("bad")
        tr = FakeTracker(cards=[card], projects={"app": ("T", "P")})
        errors, _ = go(gh, tr)
        self.assertEqual(len(errors), 1)
        self.assertEqual(len(tr.created), 1)
        self.assertEqual(tr.closed, [])

    def test_red_first_read_is_reread_and_a_newer_green_run_wins(self):
        seq = [[run(1, 1, "failure", 90)], [run(1, 1, "failure", 90), run(2, 1, "success", 5)]]
        gh = FakeGitHub([repo("app")], {})
        calls = iter(seq)
        orig = gh.__call__
        def read(endpoint, paginate=False):
            if "/actions/runs" in endpoint:
                return {"workflow_runs": next(calls)}
            return orig(endpoint, paginate)
        gh.runs["app"] = []
        gh.workflows["app"] = {1: "active"}
        tr = FakeTracker()
        errors = rm.reconcile(CONFIG, read, tr, NOW, "r", False, lambda s: None, sleep=lambda s: None)
        self.assertEqual((errors, tr.created), ([], []))

    def test_stale_green_read_does_not_close_an_open_card(self):
        card = {"id": "c1", "identifier": "GAAA-1", "url": "", "created": "x",
                "body": "<!-- red-main-state %s -->" % rm.encode_state({"repo": "app", "runs": [2], "workflows": ["wf1"]})}
        # A lagging replica first returns an older green run only; the fresh read has the failure.
        seq = iter([[run(1, 1, "success", 90)], [run(1, 1, "success", 90), run(2, 1, "failure", 5)]])
        gh = FakeGitHub([repo("app")], {"app": []}, workflows={"app": {1: "active"}})
        def read(endpoint, paginate=False):
            if "/actions/runs" in endpoint:
                return {"workflow_runs": next(seq)}
            return gh(endpoint, paginate)
        slept = []
        tr = FakeTracker(cards=[card], projects={"app": ("T", "P")})
        errors = rm.reconcile(CONFIG, read, tr, NOW, "r", False, lambda s: None, sleep=slept.append)
        self.assertEqual(errors, [])
        self.assertEqual((tr.closed, tr.created, tr.comments), ([], [], []))
        self.assertEqual(slept, [5.0])

    def test_green_repo_with_a_card_is_read_twice_before_closing(self):
        card = {"id": "c1", "identifier": "GAAA-1", "url": "", "created": "x",
                "body": "<!-- red-main-state %s -->" % rm.encode_state({"repo": "app", "runs": [1], "workflows": ["wf1"]})}
        gh = FakeGitHub([repo("app")], {"app": [run(1, 1, "failure", 90), run(2, 1, "success", 5)]})
        tr = FakeTracker(cards=[card])
        go(gh, tr)
        self.assertEqual(sum("/actions/runs" in c for c in gh.calls), 2)
        self.assertEqual(tr.closed, ["c1"])

    def test_green_repo_without_a_card_is_read_once(self):
        gh = FakeGitHub([repo("app")], {"app": [run(2, 1, "success", 5)]})
        go(gh, FakeTracker())
        self.assertEqual(sum("/actions/runs" in c for c in gh.calls), 1)

    def test_disabled_red_workflow_costs_no_sleep_or_second_read(self):
        gh = FakeGitHub([repo("app")], {"app": [run(1, 1, "failure", 5)]}, workflows={"app": {1: "disabled_manually"}})
        slept = []
        tr = FakeTracker()
        rm.reconcile(CONFIG, gh, tr, NOW, "r", False, lambda s: None, sleep=slept.append)
        self.assertEqual(slept, [])
        self.assertEqual(sum("/actions/runs" in c for c in gh.calls), 1)
        self.assertEqual(tr.created, [])

    def test_dry_run_writes_nothing(self):
        gh = FakeGitHub([repo("app")], {"app": [run(7, 1, "failure", 10)]})
        tr = FakeTracker(projects={"app": ("T", "P")})
        errors, logs = go(gh, tr, dry=True)
        self.assertEqual((tr.created, tr.updated, tr.closed), ([], [], []))
        self.assertTrue(any("opening card" in l for l in logs))

    def test_empty_repo_list_is_an_error_not_all_green(self):
        gh = FakeGitHub([repo("old", archived=True)], {})
        with self.assertRaises(mh.ReadError):
            go(gh, FakeTracker())


class PublicLogs(unittest.TestCase):
    """This repository is public: its Actions logs never name a private repo."""

    def test_private_repo_names_stay_out_of_logs_and_errors(self):
        gh = FakeGitHub([repo("secret-client"), repo("broken-client"), repo("open-tool", private=False)],
                        {"secret-client": [run(7, 1, "failure", 10)], "open-tool": [run(8, 1, "failure", 10)]})
        gh.fail.add("broken-client")
        tr = FakeTracker(projects={"secret-client": ("T", "P"), "open-tool": ("T", "P")})
        errors, logs = go(gh, tr)
        text = "\n".join(logs + errors)
        self.assertNotIn("secret-client", text)
        self.assertNotIn("broken-client", text)
        self.assertIn(rm.shown({"name": "secret-client", "private": True}), text)
        self.assertIn("open-tool", text)
        self.assertEqual(len(errors), 1)
        # The cards, in Linear, keep the real name.
        self.assertTrue(any("secret-client" in c["body"] for c in tr.created))

    def test_workflow_list_error_is_masked_too(self):
        gh = FakeGitHub([repo("secret-client")], {"secret-client": [run(7, 1, "failure", 10)]})
        def read(endpoint, paginate=False):
            if "/actions/workflows" in endpoint:
                return {"total_count": 200, "workflows": []}
            return gh(endpoint, paginate)
        logs = []
        errors = rm.reconcile(CONFIG, read, FakeTracker(), NOW, "r", True, logs.append, sleep=lambda s: None)
        self.assertEqual(len(errors), 1)
        self.assertNotIn("secret-client", "\n".join(errors + logs))

    def test_linear_error_is_masked_too(self):
        class Failing(FakeTracker):
            def create_card(self, *a, **k):
                raise mh.AlertError("Linear: title 'Red default branch: secret-client' rejected")
        gh = FakeGitHub([repo("secret-client")], {"secret-client": [run(7, 1, "failure", 10)]})
        errors, logs = go(gh, Failing(projects={"secret-client": ("T", "P")}))
        self.assertEqual(len(errors), 1)
        self.assertNotIn("secret-client", "\n".join(errors + logs))

    def test_unknown_visibility_counts_as_private(self):
        self.assertTrue(rm.shown({"name": "x"}).startswith("private-"))


class LinkedIssueProjects(unittest.TestCase):
    def test_only_exact_repo_links_count(self):
        nodes = [{"description": "see https://github.com/acme/app/pull/3", "project": {"id": "P1", "name": "one", "teams": {"nodes": [{"id": "T1"}]}}},
                 {"description": "see acme/app-template#4", "project": {"id": "P2", "name": "two", "teams": {"nodes": [{"id": "T2"}]}}},
                 {"description": "acme/app", "project": None}]
        tracker = rm.RedMainTracker(lambda q, v=None: {"issues": {"nodes": nodes}}, "T")
        self.assertEqual(tracker.linked_issue_projects("acme", "app"), [("T1", "P1", "one")])


class DoneState(unittest.TestCase):
    # Every Linear team had these two completed states on 28 Dec 2026, in this order.
    STATES = [{"id": "s-verified", "name": "Verified live", "type": "completed", "position": 0},
              {"id": "s-done", "name": "Done", "type": "completed", "position": 1000},
              {"id": "s-build", "name": "Building", "type": "started", "position": 1}]

    def test_closes_into_done_not_verified_live(self):
        self.assertEqual(rm.done_state(self.STATES), "s-done")

    def test_falls_back_to_the_first_completed_state(self):
        self.assertEqual(rm.done_state(self.STATES[:1] + self.STATES[2:]), "s-verified")

    def test_no_completed_state_is_an_error(self):
        with self.assertRaises(mh.AlertError):
            rm.done_state(self.STATES[2:])

    def test_tracker_close_sends_the_done_state(self):
        sent = []
        def call(query, variables=None):
            sent.append(variables)
            if query.startswith("query"):
                return {"issue": {"team": {"states": {"nodes": self.STATES}}}}
            return {"issueUpdate": {"success": True}}
        rm.RedMainTracker(call, "T").close({"id": "c1"})
        self.assertEqual(sent[-1], {"id": "c1", "i": {"stateId": "s-done"}})


class WatcherIsWatched(unittest.TestCase):
    """Done-when 4: Monitor Health reports a watcher that stops or runs red."""

    def entry(self):
        wl = json.loads((ROOT / "monitor-health" / "watchlist.json").read_text())
        return next(w for w in wl["workflows"] if w["workflow"] == "red-main-watch.yml")

    def obs(self, runs, count=100):
        return {"missing": False, "state": "active", "since": "2026-12-01T00:00:00Z", "runs": runs, "count_24h": count}

    def sched(self, id_, hours_ago, conclusion="success"):
        return {"id": id_, "status": "completed", "conclusion": conclusion, "html_url": f"u{id_}",
                "created_at": mh.iso(NOW - dt.timedelta(hours=hours_ago))}

    def kinds(self, obs):
        return sorted(f["kind"] for f in mh.evaluate_workflow(self.entry(), obs, NOW))

    def test_running_watcher_is_quiet(self):
        self.assertEqual(self.kinds(self.obs([self.sched(1, 0.2)])), [])

    def test_stopped_watcher_is_reported(self):
        self.assertIn("scheduled_run_late", self.kinds(self.obs([self.sched(1, 3)])))

    def test_red_watcher_is_reported(self):
        self.assertIn("last_run_failed", self.kinds(self.obs([self.sched(1, 0.2, "failure")])))

    def test_under_running_watcher_is_reported(self):
        self.assertIn("under_running", self.kinds(self.obs([self.sched(1, 0.2)], count=20)))

    def test_disabled_watcher_is_reported(self):
        obs = self.obs([self.sched(1, 0.2)])
        obs["state"] = "disabled_manually"
        self.assertEqual(self.kinds(obs), ["workflow_not_active"])


class Main(unittest.TestCase):
    def config_file(self):
        import tempfile
        d = tempfile.mkdtemp()
        p = pathlib.Path(d) / "w.json"
        p.write_text(json.dumps(CONFIG))
        return str(p)

    def test_exit_one_without_token(self):
        self.assertEqual(rm.main(["--config", self.config_file()], env={}, out=lambda s: None), 1)

    def test_exit_zero_and_one(self):
        gh = FakeGitHub([repo("app")], {"app": [run(7, 1, "failure", 10)]})
        tr = FakeTracker(projects={"app": ("T", "P")})
        self.assertEqual(rm.main(["--config", self.config_file()], read=gh, tracker=tr, now=NOW,
                                 sleep=lambda s: None, env={}, out=lambda s: None), 0)
        gh.fail.add("app")
        self.assertEqual(rm.main(["--config", self.config_file()], read=gh, tracker=tr, now=NOW,
                                 sleep=lambda s: None, env={}, out=lambda s: None), 1)

    def test_missing_linear_key_fails_the_run(self):
        t = rm.make_tracker(CONFIG, {})
        self.assertRaises(mh.ReadError, t.open_cards)
        gh = FakeGitHub([repo("app")], {"app": [run(7, 1, "success", 10)]})
        self.assertEqual(rm.main(["--config", self.config_file()], read=gh, now=NOW, env={}, out=lambda s: None), 1)

    def test_watchlist_watches_the_watcher_and_parses(self):
        wl = json.loads((ROOT / "monitor-health" / "watchlist.json").read_text())
        entry = [w for w in wl["workflows"] if w["workflow"] == "red-main-watch.yml"]
        self.assertEqual(len(entry), 1)
        self.assertEqual(entry[0]["repo"], ".github")
        self.assertTrue((ROOT / ".github" / "workflows" / "red-main-watch.yml").exists())


if __name__ == "__main__":
    unittest.main()
