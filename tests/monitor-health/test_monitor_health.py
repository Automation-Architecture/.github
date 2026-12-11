"""Offline tests for scripts/monitor_health.py (GAAA-3937).

Fake GitHub reads keyed by endpoint, a fixed clock, a fake Linear tracker
and fake Slack. No token, no network.

    python3 -m unittest discover -s tests/monitor-health -v
"""
import base64
import datetime as dt
import importlib.util
import json
import pathlib
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("monitor_health", ROOT / "scripts" / "monitor_health.py")
mh = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mh)

ORG = "acme"
NOW = dt.datetime(2026, 10, 7, 16, 0, tzinfo=dt.timezone.utc)


def ts(hours_ago):
    return mh.iso(NOW - dt.timedelta(hours=hours_ago))


def run(id_, hours_ago, conclusion="success", status="completed"):
    return {"id": id_, "created_at": ts(hours_ago), "status": status, "conclusion": conclusion,
            "html_url": f"https://github.com/{ORG}/r/actions/runs/{id_}"}


class FakeRead:
    """Endpoint -> response. A list value is served one element per call (last
    one repeats); "__404" raises NotFound, "__error" raises ReadError. Prefix
    match on the path before '?' when no exact key exists."""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []
        self.served = {}

    def __call__(self, endpoint, paginate=False):
        self.calls.append(endpoint)
        key = endpoint if endpoint in self.routes else None
        if key is None:
            path = endpoint.split("?", 1)[0]
            matches = [k for k in self.routes if k.split("?", 1)[0] == path and "?" not in k]
            key = matches[0] if matches else None
        if key is None:
            raise AssertionError(f"unexpected read {endpoint}")
        value = self.routes[key]
        if isinstance(value, list) and value and isinstance(value[0], dict) and value[0].get("__seq"):
            i = self.served.get(key, 0)
            self.served[key] = i + 1
            value = value[min(i, len(value) - 1)]["value"]
        if value == "__404":
            raise mh.NotFound(f"GET {endpoint}: HTTP 404")
        if value == "__error":
            raise mh.ReadError(f"GET {endpoint}: HTTP 502")
        return json.loads(json.dumps(value))


def seq(*values):
    return [{"__seq": True, "value": v} for v in values]


def wf_routes(repo, wf, state="active", runs=(), count=None, created_hours_ago=24 * 30):
    base = f"repos/{ORG}/{repo}/actions/workflows/{wf}"
    routes = {
        base: {"state": state, "created_at": ts(created_hours_ago), "updated_at": ts(created_hours_ago)},
        f"{base}/runs?event=schedule&per_page=20": {"total_count": len(runs), "workflow_runs": list(runs)},
    }
    if count is not None:
        since = mh.quote(">=" + mh.iso(NOW - dt.timedelta(hours=24)), safe="")
        routes[f"{base}/runs?event=schedule&created={since}&per_page=1"] = {"total_count": count, "workflow_runs": []}
    return routes


def entry(repo="r", wf="w.yml", window=27, floor=0):
    return {"repo": repo, "workflow": wf, "window_hours": window, "min_runs_24h": floor, "owner": "Engineer"}


def no_sleep(_):
    pass


class WorkflowChecks(unittest.TestCase):
    def check(self, routes, e=None):
        return mh.check_workflow(FakeRead(routes), ORG, e or entry(), NOW, sleep=no_sleep)

    def kinds(self, found):
        return sorted(f["kind"] for f in found)

    def test_healthy_daily(self):
        self.assertEqual(self.check(wf_routes("r", "w.yml", runs=[run(1, 15)])), [])

    def test_disabled_reports_state_only(self):
        found = self.check(wf_routes("r", "w.yml", state="disabled_manually", runs=[run(1, 90, "failure")]))
        self.assertEqual(self.kinds(found), ["workflow_not_active"])
        self.assertIn("disabled_manually", found[0]["message"])

    def test_disabled_inactivity(self):
        found = self.check(wf_routes("r", "w.yml", state="disabled_inactivity", runs=[run(1, 1)]))
        self.assertEqual(self.kinds(found), ["workflow_not_active"])

    def test_missing_workflow(self):
        found = self.check({f"repos/{ORG}/r/actions/workflows/w.yml": "__404"})
        self.assertEqual(self.kinds(found), ["workflow_missing"])

    def test_late_run(self):
        self.assertEqual(self.kinds(self.check(wf_routes("r", "w.yml", runs=[run(1, 30)]))), ["scheduled_run_late"])

    def test_no_run_at_all(self):
        self.assertEqual(self.kinds(self.check(wf_routes("r", "w.yml", runs=[]))), ["no_scheduled_run"])

    def test_failed_run(self):
        found = self.check(wf_routes("r", "w.yml", runs=[run(2, 3, "failure"), run(1, 27, "success")]))
        self.assertEqual(self.kinds(found), ["last_run_failed"])
        self.assertIn("`failure`", found[0]["message"])
        self.assertTrue(found[0]["url"].endswith("/2"))

    def test_late_and_failed_both_reported(self):
        found = self.check(wf_routes("r", "w.yml", runs=[run(1, 40, "cancelled")]))
        self.assertEqual(self.kinds(found), ["last_run_failed", "scheduled_run_late"])

    def test_in_progress_newest_uses_newest_completed(self):
        runs = [run(3, 0.1, None, "in_progress"), run(2, 24, "success")]
        self.assertEqual(self.check(wf_routes("r", "w.yml", runs=runs)), [])

    def test_in_progress_newest_with_failed_completed(self):
        runs = [run(3, 0.1, None, "in_progress"), run(2, 24, "failure")]
        self.assertEqual(self.kinds(self.check(wf_routes("r", "w.yml", runs=runs))), ["last_run_failed"])

    def test_under_floor(self):
        routes = wf_routes("r", "w.yml", runs=[run(1, 0.2)], count=31)
        found = self.check(routes, entry(window=2, floor=40))
        self.assertEqual(self.kinds(found), ["under_running"])
        self.assertIn("31 scheduled runs", found[0]["message"])

    def test_at_floor_ok(self):
        routes = wf_routes("r", "w.yml", runs=[run(1, 0.2)], count=40)
        self.assertEqual(self.check(routes, entry(window=2, floor=40)), [])

    def test_floor_zero_never_reads_count(self):
        read = FakeRead(wf_routes("r", "w.yml", runs=[run(1, 1)]))
        mh.check_workflow(read, ORG, entry(), NOW, sleep=no_sleep)
        self.assertFalse(any("created=" in c for c in read.calls))

    def test_stale_replica_read_is_confirmed_away(self):
        # First read is ~3 days stale (seen live 2026-10-07); the re-read is current.
        routes = wf_routes("r", "w.yml")
        key = f"repos/{ORG}/r/actions/workflows/w.yml/runs?event=schedule&per_page=20"
        routes[key] = seq({"workflow_runs": [run(1, 87)]}, {"workflow_runs": [run(2, 15), run(1, 87)]})
        slept = []
        found = mh.check_workflow(FakeRead(routes), ORG, entry(), NOW, sleep=slept.append)
        self.assertEqual(found, [])
        self.assertEqual(len(slept), 1)

    def test_stale_count_read_is_confirmed_away(self):
        routes = wf_routes("r", "w.yml", runs=[run(1, 0.2)], count=10)
        ck = next(k for k in routes if "created=" in k)
        routes[ck] = seq({"total_count": 12}, {"total_count": 70})
        self.assertEqual(self.check(routes, entry(window=2, floor=40)), [])

    def test_stale_re_read_cannot_hide_runs_seen_earlier(self):
        # Read 1: runs current, count stale. Read 2: count current, runs stale.
        # Keeping the union of runs and the max count, both checks pass.
        routes = wf_routes("r", "w.yml", count=0)
        rk = f"repos/{ORG}/r/actions/workflows/w.yml/runs?event=schedule&per_page=20"
        ck = next(k for k in routes if "created=" in k)
        routes[rk] = seq({"workflow_runs": [run(2, 0.5)]}, {"workflow_runs": [run(1, 87)]})
        routes[ck] = seq({"total_count": 10}, {"total_count": 70})
        self.assertEqual(self.check(routes, entry(window=2, floor=40)), [])

    def test_real_problem_survives_three_reads(self):
        read = FakeRead(wf_routes("r", "w.yml", runs=[run(1, 50)]))
        found = mh.check_workflow(read, ORG, entry(), NOW, sleep=no_sleep)
        self.assertEqual(self.kinds(found), ["scheduled_run_late"])
        self.assertEqual(sum(1 for c in read.calls if "/runs?" in c), 3)

    def test_newly_added_workflow_bootstrap(self):
        routes = wf_routes("r", "w.yml", runs=[], count=0, created_hours_ago=1)
        self.assertEqual(self.check(routes, entry(window=4, floor=16)), [])

    def test_bootstrap_ends_after_window(self):
        routes = wf_routes("r", "w.yml", runs=[], created_hours_ago=5)
        self.assertEqual(self.kinds(self.check(routes, entry(window=4))), ["no_scheduled_run"])

    def test_floor_suppressed_inside_first_24h_only(self):
        routes = wf_routes("r", "w.yml", runs=[run(1, 0.5)], count=5, created_hours_ago=10)
        self.assertEqual(self.check(routes, entry(window=4, floor=16)), [])
        routes = wf_routes("r", "w.yml", runs=[run(1, 0.5)], count=5, created_hours_ago=30)
        self.assertEqual(self.kinds(self.check(routes, entry(window=4, floor=16))), ["under_running"])

    def test_reenabled_workflow_gets_one_window(self):
        routes = wf_routes("r", "w.yml", runs=[run(1, 860, "failure")])
        base = f"repos/{ORG}/r/actions/workflows/w.yml"
        routes[base]["updated_at"] = ts(2)
        found = self.check(routes)
        # Old failed run still reported; lateness is not, inside the window.
        self.assertEqual(self.kinds(found), ["last_run_failed"])

    def test_read_error_propagates(self):
        routes = wf_routes("r", "w.yml")
        routes[f"repos/{ORG}/r/actions/workflows/w.yml/runs?event=schedule&per_page=20"] = "__error"
        with self.assertRaises(mh.ReadError):
            self.check(routes)

    def test_malformed_runs_response_is_read_error(self):
        routes = wf_routes("r", "w.yml")
        routes[f"repos/{ORG}/r/actions/workflows/w.yml/runs?event=schedule&per_page=20"] = {"message": "x"}
        with self.assertRaises(mh.ReadError):
            self.check(routes)


def policy_routes(revision="v2.12", changed_hours_ago=48):
    content = base64.b64encode(json.dumps({"revision": revision}).encode()).decode()
    return {
        f"repos/{ORG}/pr-bot/contents/gate/policy.json?ref=main": {"content": content},
        f"repos/{ORG}/pr-bot/commits?path=gate%2Fpolicy.json&sha=main&per_page=1":
            [{"commit": {"committer": {"date": ts(changed_hours_ago)}}}],
    }


GATE = {"name": "gate", "url": "https://gate.example/health", "expect_status": "ok", "policy_repo": "pr-bot",
        "policy_path": "gate/policy.json", "policy_ref": "main", "deploy_grace_hours": 6, "owner": "Engineer"}


class GateChecks(unittest.TestCase):
    def check(self, get, routes=None):
        return mh.check_gate(FakeRead(routes or policy_routes()), get, ORG, GATE, NOW, sleep=no_sleep)

    def test_healthy(self):
        self.assertEqual(self.check(lambda u: (200, '{"status":"ok","policyRevision":"v2.12"}')), [])

    def test_http_error(self):
        self.assertEqual([f["kind"] for f in self.check(lambda u: (503, "down"))], ["gate_unhealthy"])

    def test_unreachable(self):
        def get(u):
            raise mh.ReadError("GET x: URLError")
        found = self.check(get)
        self.assertEqual(found[0]["kind"], "gate_unhealthy")
        self.assertIn("unreachable", found[0]["message"])

    def test_bad_status(self):
        self.assertEqual(self.check(lambda u: (200, '{"status":"degraded"}'))[0]["kind"], "gate_unhealthy")

    def test_non_json(self):
        self.assertEqual(self.check(lambda u: (200, "<html>"))[0]["kind"], "gate_unhealthy")

    def test_policy_drift_after_grace(self):
        found = self.check(lambda u: (200, '{"status":"ok","policyRevision":"v2.11"}'))
        self.assertEqual(found[0]["kind"], "gate_policy_drift")
        self.assertIn("'v2.11'", found[0]["message"])

    def test_policy_drift_inside_grace_is_quiet(self):
        found = self.check(lambda u: (200, '{"status":"ok","policyRevision":"v2.11"}'), policy_routes(changed_hours_ago=2))
        self.assertEqual(found, [])

    def test_transient_unhealthy_recovers_on_retry(self):
        answers = iter([(502, "x"), (200, '{"status":"ok","policyRevision":"v2.12"}')])
        self.assertEqual(self.check(lambda u: next(answers)), [])

    def test_policy_read_error_raises(self):
        routes = policy_routes()
        routes[f"repos/{ORG}/pr-bot/contents/gate/policy.json?ref=main"] = "__error"
        with self.assertRaises(mh.ReadError):
            self.check(lambda u: (200, '{"status":"ok","policyRevision":"v2.12"}'), routes)


CODEX = {"check_name": "agency-delivery/gate", "app_slug": "agency-delivery-gate", "code_prefix": "CODEX_",
         "max_age_hours": 6, "alert_missing_gate_check": True, "exclude_repos": ["rmbc"],
         "ignore_labels": ["hold"], "owner": "Engineer"}


def gate_run(id_, conclusion, summary, started_hours_ago=0.1):
    return {"id": id_, "name": "agency-delivery/gate", "app": {"slug": "agency-delivery-gate"},
            "status": "completed", "conclusion": conclusion, "started_at": ts(started_hours_ago),
            "html_url": f"https://github.com/x/runs/{id_}", "output": {"summary": summary}}


def ci_run(started_hours_ago):
    return {"id": 1, "name": "test", "app": {"slug": "github-actions"}, "status": "completed",
            "conclusion": "success", "started_at": ts(started_hours_ago)}


def pr_routes(items, prs, total=None):
    q = mh.quote(f"org:{ORG} is:pr is:open archived:false", safe="")
    routes = {f"search/issues?q={q}&per_page=100": [{"total_count": len(items) if total is None else total,
                                                    "incomplete_results": False, "items": items}]}
    for (repo, n), (sha, runs, draft) in prs.items():
        routes[f"repos/{ORG}/{repo}/pulls/{n}"] = {"head": {"sha": sha}, "state": "open", "created_at": ts(100), "draft": draft}
        routes[f"repos/{ORG}/{repo}/commits/{sha}/check-runs?per_page=100"] = [{"check_runs": runs}]
    return routes


def item(repo, n, draft=False, labels=()):
    return {"repository_url": f"https://api.github.com/repos/{ORG}/{repo}", "number": n, "draft": draft,
            "labels": [{"name": l} for l in labels]}


MISSING = "- `CI_MISSING`: x\n- `CODEX_REVIEW_MISSING`: No completed Codex review exists"


class CodexBlockers(unittest.TestCase):
    def check(self, routes, cfg=CODEX):
        found, errors = mh.check_codex_blockers(FakeRead(routes), ORG, cfg, NOW)
        self.assertEqual(errors, [])
        return found

    def test_one_unreadable_pr_does_not_stop_the_scan(self):
        routes = pr_routes([item("app", 4), item("app", 5)],
                           {("app", 5): ("a" * 40, [ci_run(8), gate_run(9, "failure", MISSING)], False)})
        routes[f"repos/{ORG}/app/pulls/4"] = "__error"
        found, errors = mh.check_codex_blockers(FakeRead(routes), ORG, CODEX, NOW)
        self.assertEqual([f["subject"] for f in found], ["app#5"])
        self.assertEqual(len(errors), 1)
        self.assertTrue(errors[0].startswith("app#4: "))

    def test_aged_codex_blocker(self):
        routes = pr_routes([item("app", 5)], {("app", 5): ("a" * 40, [ci_run(8), gate_run(9, "failure", MISSING)], False)})
        found = self.check(routes)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["kind"], "codex_blocker_aged")
        self.assertIn("CODEX_REVIEW_MISSING", found[0]["message"])
        self.assertNotIn("CI_MISSING", found[0]["message"])
        self.assertEqual(found[0]["subject"], "app#5")

    def test_young_blocker_is_quiet(self):
        routes = pr_routes([item("app", 5)], {("app", 5): ("a" * 40, [ci_run(2), gate_run(9, "failure", MISSING)], False)})
        self.assertEqual(self.check(routes), [])

    def test_non_codex_blocker_is_quiet(self):
        runs = [ci_run(10), gate_run(9, "failure", "- `CI_NOT_SUCCESSFUL`: x")]
        self.assertEqual(self.check(pr_routes([item("app", 5)], {("app", 5): ("a" * 40, runs, False)})), [])

    def test_passing_gate_is_quiet(self):
        runs = [ci_run(10), gate_run(9, "success", "No policy blockers for this candidate.")]
        self.assertEqual(self.check(pr_routes([item("app", 5)], {("app", 5): ("a" * 40, runs, False)})), [])

    def test_newest_gate_run_wins(self):
        runs = [ci_run(10), gate_run(9, "failure", MISSING), gate_run(12, "success", "No policy blockers")]
        self.assertEqual(self.check(pr_routes([item("app", 5)], {("app", 5): ("a" * 40, runs, False)})), [])

    def test_other_apps_gate_named_check_ignored(self):
        fake = gate_run(20, "success", "ok")
        fake["app"] = {"slug": "someone-else"}
        runs = [ci_run(10), gate_run(9, "failure", MISSING), fake]
        self.assertEqual(len(self.check(pr_routes([item("app", 5)], {("app", 5): ("a" * 40, runs, False)}))), 1)

    def test_missing_gate_check_aged(self):
        found = self.check(pr_routes([item("app", 5)], {("app", 5): ("a" * 40, [ci_run(10)], False)}))
        self.assertEqual(found[0]["kind"], "gate_check_missing")

    def test_missing_gate_check_can_be_disabled(self):
        cfg = dict(CODEX, alert_missing_gate_check=False)
        self.assertEqual(self.check(pr_routes([item("app", 5)], {("app", 5): ("a" * 40, [ci_run(10)], False)}), cfg), [])

    def test_closed_pr_still_in_search_index_is_skipped(self):
        routes = pr_routes([item("app", 5)], {("app", 5): ("a" * 40, [ci_run(8), gate_run(9, "failure", MISSING)], False)})
        routes[f"repos/{ORG}/app/pulls/5"]["state"] = "closed"
        self.assertEqual(self.check(routes), [])

    def test_drafts_excluded_repos_and_hold_labels_skipped(self):
        items = [item("app", 1, draft=True), item("rmbc", 2), item("app", 3, labels=["Hold"])]
        self.assertEqual(self.check(pr_routes(items, {})), [])

    def test_pull_reported_draft_skipped(self):
        routes = pr_routes([item("app", 5)], {("app", 5): ("a" * 40, [ci_run(10), gate_run(9, "failure", MISSING)], True)})
        self.assertEqual(self.check(routes), [])

    def test_key_changes_with_head(self):
        r1 = self.check(pr_routes([item("app", 5)], {("app", 5): ("a" * 40, [ci_run(8), gate_run(9, "failure", MISSING)], False)}))
        r2 = self.check(pr_routes([item("app", 5)], {("app", 5): ("b" * 40, [ci_run(8), gate_run(9, "failure", MISSING)], False)}))
        self.assertNotEqual(r1[0]["key"], r2[0]["key"])

    def test_incomplete_search_is_read_error(self):
        routes = pr_routes([item("app", 5)], {})
        key = next(k for k in routes if k.startswith("search/"))
        routes[key][0]["incomplete_results"] = True
        with self.assertRaises(mh.ReadError):
            self.check(routes)

    def test_truncated_search_is_read_error(self):
        with self.assertRaises(mh.ReadError):
            self.check(pr_routes([item("app", 5)], {}, total=2))

    def test_foreign_repository_url_is_read_error(self):
        bad = item("app", 5)
        bad["repository_url"] = "https://api.github.com/repos/other/app"
        with self.assertRaises(mh.ReadError):
            self.check(pr_routes([bad], {}))


class Planning(unittest.TestCase):
    F1 = mh.finding("last_run_failed", "r/a.yml", "failed")
    F2 = mh.finding("workflow_not_active", "r/b.yml", "disabled")

    def issue(self, findings):
        _, body = mh.render_issue(findings, NOW, "run", True)
        return {"id": "i7", "url": "https://linear.app/acme/issue/OPS-7", "body": body}

    def test_create_when_problems_and_no_issue(self):
        p = mh.plan([self.F1], None)
        self.assertEqual((p["action"], p["new"]), ("create", [self.F1["key"]]))

    def test_none_when_clean_and_no_issue(self):
        self.assertEqual(mh.plan([], None)["action"], "none")

    def test_refresh_when_same_problems(self):
        self.assertEqual(mh.plan([self.F1], self.issue([self.F1]))["action"], "refresh")

    def test_update_with_diff(self):
        p = mh.plan([self.F2], self.issue([self.F1]))
        self.assertEqual((p["action"], p["new"], p["resolved"]), ("update", [self.F2["key"]], [self.F1["key"]]))

    def test_close_when_all_clear(self):
        p = mh.plan([], self.issue([self.F1]))
        self.assertEqual((p["action"], p["resolved"]), ("close", [self.F1["key"]]))

    def test_issue_without_state_marker_is_updated(self):
        p = mh.plan([self.F1], {"id": "i1", "body": "edited by someone"})
        self.assertEqual(p["action"], "update")

    def test_issue_body_mentions_missing_slack(self):
        _, body = mh.render_issue([self.F1], NOW, "run", False)
        self.assertIn("SLACK_ALERTS_BOT_TOKEN", body)
        _, body = mh.render_issue([self.F1], NOW, "run", True)
        self.assertNotIn("SLACK_ALERTS_BOT_TOKEN", body)

    def test_slack_text_truncates(self):
        many = [mh.finding("last_run_failed", f"r/{i}.yml", "x" * 200) for i in range(40)]
        text = mh.slack_text(mh.plan(many, None), many, "issue", "run")
        self.assertLessEqual(len(text), mh.SLACK_TEXT_LIMIT + 40)
        self.assertIn("truncated", text)



class FakeAlerts:
    """A fake Linear tracker (the alert issue channel) plus fake Slack."""

    def __init__(self, issues=()):
        self.issues = list(issues)
        self.ops = []
        self.posts = []
        self.fail = {}
        self.owner_cards = []

    def _check(self, op):
        if op in self.fail:
            raise self.fail[op]

    def find_open(self, label):
        self._check("find")
        found = [i for i in self.issues if i["label"] == label and i["state"] == "open"]
        return min(found, key=lambda i: i["n"]) if found else None

    def find_owner_cards(self):
        self._check("owner_cards")
        return list(self.owner_cards)

    def create(self, title, body, label, priority=None):
        self._check("create")
        n = len(self.issues) + 1
        issue = {"id": f"i{n}", "n": n, "url": f"https://linear.app/acme/issue/OPS-{n}", "title": title,
                 "body": body, "label": label, "state": "open"}
        if priority is not None:
            issue["priority"] = priority
        self.issues.append(issue)
        self.ops.append(("create", label))
        return issue

    def create_owned(self, title, body, assignee_id=None):
        self._check("create_owned")
        issue = self.create(title, body, mh.OWNER_LABEL)
        issue["assignee"] = assignee_id
        issue["identifier"] = f"GAAA-{issue['n']}"
        self.owner_cards.append({"id": issue["id"], "identifier": issue["identifier"], "url": issue["url"],
                                 "body": body, "title": title, "state": "unstarted"})
        return issue

    def update(self, issue, title=None, body=None, priority=None):
        self._check("update")
        self.ops.append(("update", issue["id"]))
        if title is not None:
            issue["title"] = title
        if body is not None:
            issue["body"] = body
        if priority is not None:
            issue["priority"] = priority

    def comment(self, issue, body):
        self._check("comment")
        self.ops.append(("comment", issue["id"], body))

    def close(self, issue):
        self._check("close")
        self.ops.append(("close", issue["id"]))
        issue["state"] = "closed"

    def post(self, channel, text):
        self.posts.append((channel, text))


CONFIG = {"org": ORG, "workflows": [entry("r", "a.yml")], "slack_channel": "C123",
          "linear": {"team_id": "team-1", "project_id": "proj-1", "assignee_id": "user-1"}}
SLACK = {"SLACK_BOT_TOKEN": "xoxb-test"}


class Main(unittest.TestCase):
    def run_main(self, routes, alerts, env=None, get=None, tracker=True):
        out = []
        env = dict({"RUN_URL": "https://run"}, **(env or {}))
        cfg = pathlib.Path(self.tmp) / "w.json"
        cfg.write_text(json.dumps(CONFIG))
        rc = mh.main(["--config", str(cfg)], read=FakeRead(routes), tracker=alerts if tracker else None,
                     post=alerts.post, get=get or (lambda u: (200, "{}")), now=NOW, sleep=no_sleep, env=env,
                     out=out.append)
        return rc, out

    def setUp(self):
        import tempfile
        self.tmp = tempfile.mkdtemp()

    def test_problem_creates_issue_and_posts_slack(self):
        alerts = FakeAlerts()
        rc, out = self.run_main(wf_routes("r", "a.yml", runs=[run(1, 2, "failure")]), alerts, SLACK)
        self.assertEqual(rc, 0)
        # create (slack_pending=true), post, then clear the pending flag
        self.assertEqual([o[0] for o in alerts.ops], ["create", "update"])
        self.assertEqual(alerts.ops[0], ("create", "monitor-health"))
        self.assertEqual(len(alerts.posts), 1)
        self.assertEqual(alerts.posts[0][0], "C123")
        self.assertIn("new problems", alerts.posts[0][1])
        self.assertIn("https://linear.app/acme/issue/OPS-1", alerts.posts[0][1])
        self.assertFalse(mh.issue_state(alerts.issues[0])["slack_pending"])

    def test_no_slack_warns_but_succeeds(self):
        alerts = FakeAlerts()
        rc, out = self.run_main(wf_routes("r", "a.yml", runs=[run(1, 2, "failure")]), alerts)
        self.assertEqual(rc, 0)
        self.assertEqual(alerts.posts, [])
        self.assertTrue(any("SLACK_ALERTS_BOT_TOKEN is not set" in o for o in out))
        self.assertIn("SLACK_ALERTS_BOT_TOKEN", alerts.issues[0]["body"])

    def test_same_problems_next_hour_is_quiet(self):
        alerts = FakeAlerts()
        routes = wf_routes("r", "a.yml", runs=[run(1, 2, "failure")])
        self.run_main(routes, alerts, SLACK)
        alerts.ops.clear(); alerts.posts.clear()
        rc, _ = self.run_main(routes, alerts, SLACK)
        self.assertEqual(rc, 0)
        self.assertEqual(alerts.posts, [])
        self.assertEqual([o[0] for o in alerts.ops], ["update"])

    def test_recovery_closes_issue(self):
        alerts = FakeAlerts()
        self.run_main(wf_routes("r", "a.yml", runs=[run(1, 2, "failure")]), alerts)
        alerts.ops.clear()
        rc, _ = self.run_main(wf_routes("r", "a.yml", runs=[run(2, 1), run(1, 2, "failure")]), alerts, SLACK)
        self.assertEqual(rc, 0)
        self.assertEqual(alerts.ops[-1], ("close", "i1"))
        self.assertEqual(alerts.ops[-2][0], "comment")
        self.assertIn("all clear", alerts.posts[-1][1])

    def test_dry_run_writes_nothing(self):
        alerts = FakeAlerts()
        rc, _ = self.run_main(wf_routes("r", "a.yml", runs=[run(1, 2, "failure")]), alerts,
                              dict(SLACK, DRY_RUN="true", HEARTBEAT="true"))
        self.assertEqual((rc, alerts.ops, alerts.posts), (0, [], []))

    def test_read_error_is_reported_and_fails_run(self):
        alerts = FakeAlerts()
        routes = wf_routes("r", "a.yml")
        routes[f"repos/{ORG}/r/actions/workflows/a.yml/runs?event=schedule&per_page=20"] = "__error"
        rc, out = self.run_main(routes, alerts, SLACK)
        self.assertEqual(rc, 1)
        self.assertIn("read_error:reconciler", mh.issue_state(alerts.issues[0])["keys"])
        self.assertEqual(len(alerts.posts), 1)
        self.assertTrue(any(o.startswith("::error::read failed") for o in out))

    def test_dead_slack_fails_run_after_issue(self):
        alerts = FakeAlerts()

        def post(channel, text):
            raise mh.AlertError("Slack answered HTTP 200 'channel_not_found', not ok")
        alerts.post = post
        rc, out = self.run_main(wf_routes("r", "a.yml", runs=[run(1, 2, "failure")]), alerts, SLACK)
        self.assertEqual(rc, 1)
        self.assertEqual(len(alerts.issues), 1)
        self.assertTrue(any("alert delivery failed" in o for o in out))

    def test_test_dead_slack_uses_dead_channel(self):
        alerts = FakeAlerts()
        self.run_main(wf_routes("r", "a.yml", runs=[run(1, 2, "failure")]), alerts, dict(SLACK, TEST_DEAD_SLACK="true"))
        self.assertEqual(alerts.posts[0][0], mh.DEAD_SLACK_CHANNEL)

    def test_test_dead_slack_fails_even_with_unchanged_findings(self):
        alerts = FakeAlerts()
        routes = wf_routes("r", "a.yml", runs=[run(1, 2, "failure")])
        self.run_main(routes, alerts)

        def post(channel, text):
            raise mh.AlertError("Slack answered HTTP 200 'channel_not_found', not ok")
        alerts.post = post
        rc, out = self.run_main(routes, alerts, {"TEST_DEAD_SLACK": "true"})
        self.assertEqual(rc, 1)
        self.assertEqual(alerts.ops[-1][0], "update")  # issue still refreshed

    def failing_post(self, alerts):
        def post(channel, text):
            alerts.attempts = getattr(alerts, "attempts", 0) + 1
            raise mh.AlertError("Slack answered HTTP 500 'x', not ok")
        return post

    def test_incomplete_scan_does_not_resolve_unseen_problems(self):
        alerts = FakeAlerts()
        routes = wf_routes("r", "a.yml", runs=[run(1, 2, "failure")])
        self.run_main(routes, alerts, SLACK)
        alerts.posts.clear()
        broken = wf_routes("r", "a.yml")
        broken[f"repos/{ORG}/r/actions/workflows/a.yml/runs?event=schedule&per_page=20"] = "__error"
        rc, _ = self.run_main(broken, alerts, SLACK)
        self.assertEqual(rc, 1)
        state = mh.issue_state(alerts.issues[0])
        self.assertIn("last_run_failed:r/a.yml", state["keys"])  # carried, not resolved
        self.assertIn("read_error:reconciler", state["keys"])
        self.assertNotIn("Resolved: r/a.yml", alerts.posts[-1][1])
        self.assertIn("not re-checked", alerts.issues[0]["body"])

    def test_issue_lookup_failure_still_reaches_slack(self):
        alerts = FakeAlerts()
        alerts.fail["find"] = mh.ReadError("Linear issue lookup: Linear answered HTTP 401")
        rc, out = self.run_main(wf_routes("r", "a.yml", runs=[run(1, 2, "failure")]), alerts, SLACK)
        self.assertEqual(rc, 1)
        self.assertEqual(len(alerts.posts), 1)
        self.assertIn("cannot read its Linear alert issue", alerts.posts[0][1])
        self.assertIn("r/a.yml", alerts.posts[0][1])

    def test_issue_write_failure_still_reaches_slack(self):
        alerts = FakeAlerts()
        alerts.fail["create"] = mh.AlertError("Linear answered HTTP 400")
        rc, out = self.run_main(wf_routes("r", "a.yml", runs=[run(1, 2, "failure")]), alerts, SLACK)
        self.assertEqual(rc, 1)
        self.assertEqual(len(alerts.posts), 1)
        self.assertIn("could not write its Linear alert issue", alerts.posts[0][1])
        self.assertIn("r/a.yml", alerts.posts[0][1])

    def test_missing_linear_key_fails_run_and_reaches_slack(self):
        alerts = FakeAlerts()
        rc, out = self.run_main(wf_routes("r", "a.yml", runs=[run(1, 2, "failure")]), alerts, SLACK, tracker=False)
        self.assertEqual(rc, 1)
        self.assertIn("LINEAR_API_KEY is not set", alerts.posts[0][1])
        self.assertTrue(any("alert delivery failed" in o for o in out))

    def test_failed_slack_is_resent_next_run(self):
        alerts = FakeAlerts()
        good_post = alerts.post
        alerts.post = self.failing_post(alerts)
        routes = wf_routes("r", "a.yml", runs=[run(1, 2, "failure")])
        rc, _ = self.run_main(routes, alerts, SLACK)
        self.assertEqual(rc, 1)
        self.assertEqual(alerts.attempts, 2)  # retried once
        self.assertTrue(mh.issue_state(alerts.issues[0])["slack_pending"])
        alerts.post = good_post
        rc, _ = self.run_main(routes, alerts, SLACK)
        self.assertEqual(rc, 0)
        self.assertEqual(len(alerts.posts), 1)
        self.assertIn("re-sent", alerts.posts[0][1])
        self.assertFalse(mh.issue_state(alerts.issues[0])["slack_pending"])
        rc, _ = self.run_main(routes, alerts, SLACK)
        self.assertEqual(len(alerts.posts), 1)  # nothing more once delivered

    def test_failed_close_post_keeps_issue_open_and_retries(self):
        alerts = FakeAlerts()
        self.run_main(wf_routes("r", "a.yml", runs=[run(1, 2, "failure")]), alerts, SLACK)
        good_post = alerts.post
        alerts.post = self.failing_post(alerts)
        healthy = wf_routes("r", "a.yml", runs=[run(2, 1), run(1, 2, "failure")])
        rc, _ = self.run_main(healthy, alerts, SLACK)
        self.assertEqual(rc, 1)
        self.assertEqual(alerts.issues[0]["state"], "open")
        alerts.post = good_post
        rc, _ = self.run_main(healthy, alerts, SLACK)
        self.assertEqual(rc, 0)
        self.assertEqual(alerts.issues[0]["state"], "closed")
        self.assertIn("all clear", alerts.posts[-1][1])

    def test_state_marker_survives_hostile_message(self):
        f = mh.finding("last_run_failed", "r/a.yml", "boom --> <!-- x")
        _, body = mh.render_issue([f], NOW, "run", True)
        self.assertEqual(body.split("monitor-health-state", 1)[1].count("-->"), 1)
        self.assertEqual(mh.issue_state({"body": body})["findings"][0]["message"], "boom --> <!-- x")

    def test_state_marker_survives_linear_markdown_escaping(self):
        # Linear stores descriptions as Markdown and escapes [ ] _ * in them:
        # a JSON marker came back as {"keys":\["a"\]} when tested on 2026-10-29.
        f = mh.finding("last_run_failed", "r/a_b.yml", "[x] *y* _z_")
        _, body = mh.render_issue([f], NOW, "run", True)
        escaped = body
        for ch in "[]_*":
            escaped = escaped.replace(ch, "\\" + ch)
        self.assertEqual(mh.issue_state({"body": escaped})["findings"][0]["message"], "[x] *y* _z_")

    def test_heartbeat_to_slack(self):
        alerts = FakeAlerts()
        rc, _ = self.run_main(wf_routes("r", "a.yml", runs=[run(1, 2)]), alerts, dict(SLACK, HEARTBEAT="true"))
        self.assertEqual(rc, 0)
        self.assertEqual(len(alerts.posts), 1)
        self.assertIn("weekly heartbeat", alerts.posts[0][1])

    def test_heartbeat_falls_back_to_issue_comment(self):
        alerts = FakeAlerts()
        rc, _ = self.run_main(wf_routes("r", "a.yml", runs=[run(1, 2)]), alerts, {"HEARTBEAT": "true"})
        self.assertEqual(rc, 0)
        self.assertEqual(alerts.ops[0], ("create", mh.HEARTBEAT_LABEL))
        self.assertEqual(alerts.ops[-1][0], "comment")
        self.assertIn("weekly heartbeat", alerts.ops[-1][2])

    def test_missing_token_fails(self):
        rc = mh.main(["--config", str(ROOT / "monitor-health" / "watchlist.json")], env={}, out=lambda s: None)
        self.assertEqual(rc, 1)


class FakeLinear:
    """Records GraphQL calls and answers them from canned data."""

    def __init__(self, issues=(), labels=(), states=None, unsuccessful=()):
        self.issues, self.labels, self.unsuccessful = list(issues), list(labels), set(unsuccessful)
        self.states = states if states is not None else [
            {"id": "s-done", "type": "completed", "position": 3}, {"id": "s-todo", "type": "unstarted", "position": 1},
            {"id": "s-old", "type": "completed", "position": 9}]
        self.calls = []

    def __call__(self, query, variables=None):
        self.calls.append((query, variables or {}))
        if query.startswith("query($team:ID!,$label:String!){issues"):
            return {"issues": {"nodes": self.issues}}
        if "description:{contains" in query:
            if getattr(self, "owner_always_next", False):
                n = sum(1 for q, _ in self.calls if "description:{contains" in q)
                return {"issues": {"nodes": [], "pageInfo": {"hasNextPage": True, "endCursor": f"p{n}"}}}
            pages = getattr(self, "owner_pages", None)
            if pages is not None:
                after = (variables or {}).get("after")
                page = next(p for p in pages if p["after"] == after)
                return {"issues": {"nodes": page["nodes"], "pageInfo": page["pageInfo"]}}
            return {"issues": {"nodes": getattr(self, "owner_nodes", []),
                               "pageInfo": {"hasNextPage": False, "endCursor": None}}}
        if "labels(filter" in query:
            return {"team": {"labels": {"nodes": [{"id": l} for l in self.labels]}}}
        if "issueLabelCreate" in query:
            return {"issueLabelCreate": {"success": True, "issueLabel": {"id": "new-label"}}}
        if "issueCreate" in query:
            return {"issueCreate": {"success": "issueCreate" not in self.unsuccessful, "issue": {
                "id": "x1", "identifier": "OPS-1", "url": "u", "description": variables["i"]["description"]}}}
        if "states" in query:
            return {"team": {"states": {"nodes": self.states}}}
        for field in ("issueUpdate", "commentCreate"):
            if field in query:
                return {field: {"success": field not in self.unsuccessful}}
        raise AssertionError(query)


class LinearTrackerTests(unittest.TestCase):
    def test_lookup_filters_team_label_open_state_and_own_issues(self):
        call = FakeLinear(issues=[{"id": "b", "createdAt": "2026-10-02", "description": "two"},
                                  {"id": "a", "createdAt": "2026-10-01", "description": "one"}])
        issue = mh.LinearTracker(call, "team-1").find_open("monitor-health")
        q, v = call.calls[0]
        self.assertIn("creator:{isMe:{eq:true}}", q)  # only issues this key created carry state
        self.assertIn('nin:[\"completed\",\"canceled\",\"duplicate\"]', q)
        self.assertEqual(v, {"team": "team-1", "label": "monitor-health"})
        self.assertEqual((issue["id"], issue["body"]), ("a", "one"))  # the oldest open issue wins

    def test_lookup_failure_is_read_error(self):
        def call(q, v=None):
            raise mh.AlertError("Linear answered HTTP 401")
        with self.assertRaises(mh.ReadError):
            mh.LinearTracker(call, "team-1").find_open("monitor-health")

    def test_create_sets_team_project_assignee_and_label(self):
        call = FakeLinear(labels=["lbl-1"])
        issue = mh.LinearTracker(call, "team-1", "proj-1", "user-1").create("T", "B", "monitor-health")
        fields = next(v["i"] for q, v in call.calls if "issueCreate" in q)
        self.assertEqual(fields, {"teamId": "team-1", "title": "T", "description": "B", "labelIds": ["lbl-1"],
                                  "projectId": "proj-1", "assigneeId": "user-1"})
        self.assertEqual(issue["body"], "B")

    def test_create_makes_the_label_when_missing(self):
        call = FakeLinear()
        mh.LinearTracker(call, "team-1").create("T", "B", "monitor-health")
        self.assertTrue(any("issueLabelCreate" in q for q, _ in call.calls))
        fields = next(v["i"] for q, v in call.calls if "issueCreate" in q)
        self.assertEqual(fields["labelIds"], ["new-label"])

    def test_close_moves_to_the_first_completed_state(self):
        call = FakeLinear()
        mh.LinearTracker(call, "team-1").close({"id": "x1"})
        q, v = call.calls[-1]
        self.assertEqual(v, {"id": "x1", "i": {"stateId": "s-done"}})

    def test_close_without_completed_state_is_alert_error(self):
        call = FakeLinear(states=[{"id": "s", "type": "started", "position": 1}])
        with self.assertRaises(mh.AlertError):
            mh.LinearTracker(call, "team-1").close({"id": "x1"})

    def test_unsuccessful_mutations_are_alert_errors(self):
        for field, act in (("issueCreate", lambda t: t.create("T", "B", "monitor-health")),
                           ("issueUpdate", lambda t: t.update({"id": "x1", "body": "old"}, body="new")),
                           ("commentCreate", lambda t: t.comment({"id": "x1"}, "c")),
                           ("issueUpdate", lambda t: t.close({"id": "x1"}))):
            with self.subTest(field=field), self.assertRaises(mh.AlertError):
                act(mh.LinearTracker(FakeLinear(labels=["l"], unsuccessful=[field]), "team-1"))

    def test_failed_update_leaves_the_local_body(self):
        issue = {"id": "x1", "body": "old"}
        with self.assertRaises(mh.AlertError):
            mh.LinearTracker(FakeLinear(unsuccessful=["issueUpdate"]), "team-1").update(issue, body="new")
        self.assertEqual(issue["body"], "old")

    def test_update_keeps_the_local_body_in_step(self):
        issue = {"id": "x1", "body": "old"}
        mh.LinearTracker(FakeLinear(), "team-1").update(issue, body="new")
        self.assertEqual(issue["body"], "new")

    def test_update_sends_priority(self):
        call = FakeLinear()
        issue = {"id": "x1", "body": "old"}
        mh.LinearTracker(call, "team-1").update(issue, body="new", priority=mh.PRIORITY_HIGH)
        fields = next(v["i"] for q, v in call.calls if "issueUpdate" in q)
        self.assertEqual(fields["priority"], mh.PRIORITY_HIGH)
        self.assertEqual(issue["priority"], mh.PRIORITY_HIGH)

    def test_create_owned_names_the_owner_and_skips_engineer(self):
        call = FakeLinear(labels=["lbl-1"])
        issue = mh.LinearTracker(call, "team-1", "proj-1", "engineer-id").create_owned(
            "Monitor Health owner: Brad Wilcox — r/a.yml", "body", "user-brad")
        fields = next(v["i"] for q, v in call.calls if "issueCreate" in q)
        self.assertEqual(fields["assigneeId"], "user-brad")
        self.assertEqual(fields["labelIds"], ["lbl-1"])
        self.assertNotIn("engineer-id", fields.values())
        self.assertEqual(issue["body"], "body")
        unassigned = FakeLinear(labels=["lbl-1"])
        mh.LinearTracker(unassigned, "team-1", "proj-1", "engineer-id").create_owned("T", "B", None)
        fields = next(v["i"] for q, v in unassigned.calls if "issueCreate" in q)
        self.assertNotIn("assigneeId", fields)

    def test_find_owner_cards_reads_the_marker_search(self):
        call = FakeLinear()
        call.owner_nodes = [{"id": "c1", "identifier": "GAAA-9", "url": "https://linear.app/x",
                             "description": "<!-- monitor-health-owner-key:6c617374 -->",
                             "createdAt": "2026-09-01T00:00:00Z", "updatedAt": "2026-10-01T00:00:00Z",
                             "completedAt": "2026-10-02T00:00:00Z", "canceledAt": None,
                             "state": {"type": "completed"}}]
        cards = mh.LinearTracker(call, "team-1").find_owner_cards()
        q, v = call.calls[0]
        self.assertIn("description:{contains:$q}", q)
        self.assertIn("labels:{name:{eq:$label}}", q)
        self.assertIn("pageInfo{hasNextPage endCursor}", q)
        self.assertIn("completedAt", q)
        self.assertIn("canceledAt", q)
        self.assertEqual(v["q"], mh.OWNER_CARD_MARKER)
        self.assertEqual(v["label"], mh.OWNER_LABEL)
        self.assertEqual(cards[0]["identifier"], "GAAA-9")
        self.assertEqual(cards[0]["state"], "completed")
        self.assertEqual(cards[0]["closed_at"], "2026-10-02T00:00:00Z")

    def test_find_owner_cards_pages_past_fifty(self):
        call = FakeLinear()
        node = lambda ident, state: {
            "id": ident, "identifier": ident, "url": f"https://linear.app/x/{ident}",
            "description": "<!-- monitor-health-owner-key:61 -->",
            "createdAt": "2026-09-01T00:00:00Z", "updatedAt": "2026-10-01T00:00:00Z",
            "completedAt": None, "canceledAt": None, "state": {"type": state}}
        call.owner_pages = [
            {"after": None, "nodes": [node("GAAA-1", "started")],
             "pageInfo": {"hasNextPage": True, "endCursor": "c2"}},
            {"after": "c2", "nodes": [node("GAAA-2", "canceled")],
             "pageInfo": {"hasNextPage": False, "endCursor": None}},
        ]
        cards = mh.LinearTracker(call, "team-1").find_owner_cards()
        self.assertEqual([c["identifier"] for c in cards], ["GAAA-1", "GAAA-2"])
        self.assertEqual(len(call.calls), 2)
        self.assertIsNone(call.calls[0][1]["after"])
        self.assertEqual(call.calls[1][1]["after"], "c2")
        self.assertEqual(call.calls[0][1]["label"], mh.OWNER_LABEL)

    def test_find_owner_cards_refuses_a_truncated_page(self):
        call = FakeLinear()
        call.owner_always_next = True
        with self.assertRaises(mh.ReadError):
            mh.LinearTracker(call, "team-1").find_owner_cards()
        self.assertEqual(len(call.calls), mh.OWNER_CARD_PAGE_LIMIT)


class SlackPost(unittest.TestCase):
    def fake(self, status, body, seen=None):
        class Resp:
            def __init__(s):
                s.status = status
            def read(s):
                return body.encode()
            def __enter__(s):
                return s
            def __exit__(s, *a):
                return False

        def urlopen(req, timeout):
            if seen is not None:
                seen.append(req)
            return Resp()
        return urlopen

    def with_urlopen(self, fake, fn):
        orig = mh.urllib.request.urlopen
        mh.urllib.request.urlopen = fake
        try:
            return fn()
        finally:
            mh.urllib.request.urlopen = orig

    def test_ok(self):
        seen = []
        self.with_urlopen(self.fake(200, '{"ok":true}', seen), lambda: mh.slack_poster("xoxb-1")("C123", "hi"))
        self.assertEqual(json.loads(seen[0].data), {"channel": "C123", "text": "hi"})
        self.assertEqual(seen[0].get_header("Authorization"), "Bearer xoxb-1")

    def scripted(self, answers, seen):
        answers = iter(answers)

        class Resp:
            def __init__(s, body):
                s.status, s.body = 200, body
            def read(s):
                return s.body.encode()
            def __enter__(s):
                return s
            def __exit__(s, *a):
                return False

        def urlopen(req, timeout):
            seen.append(req.full_url.rsplit("/", 1)[1])
            return Resp(next(answers))
        return urlopen

    def test_not_in_channel_joins_then_posts(self):
        seen = []
        fake = self.scripted(['{"ok":false,"error":"not_in_channel"}', '{"ok":true}', '{"ok":true}'], seen)
        self.with_urlopen(fake, lambda: mh.slack_poster("xoxb-1")("C123", "hi"))
        self.assertEqual(seen, ["chat.postMessage", "conversations.join", "chat.postMessage"])

    def test_failed_join_is_alert_error(self):
        seen = []
        fake = self.scripted(['{"ok":false,"error":"not_in_channel"}', '{"ok":false,"error":"is_archived"}'], seen)
        with self.assertRaises(mh.AlertError) as cm:
            self.with_urlopen(fake, lambda: mh.slack_poster("xoxb-1")("C123", "hi"))
        self.assertIn("is_archived", str(cm.exception))

    def test_not_ok_raises_without_token(self):
        def go():
            mh.slack_poster("xoxb-SECRET")("C123", "hi")
        with self.assertRaises(mh.AlertError) as cm:
            self.with_urlopen(self.fake(200, '{"ok":false,"error":"channel_not_found"}'), go)
        self.assertIn("channel_not_found", str(cm.exception))
        self.assertNotIn("SECRET", str(cm.exception))



class GhReader(unittest.TestCase):
    def fake_run(self, results):
        calls = []

        def run(args, **kw):
            calls.append(args)
            rc, out, err = results[min(len(calls) - 1, len(results) - 1)]
            return mh.subprocess.CompletedProcess(args, rc, out, err)
        return run, calls

    def with_run(self, results, fn):
        orig = mh.subprocess.run
        run, calls = self.fake_run(results)
        mh.subprocess.run = run
        try:
            return fn(), calls
        finally:
            mh.subprocess.run = orig

    def test_retries_transient_then_succeeds(self):
        read = mh.gh_reader("t", sleep=lambda s: None)
        value, calls = self.with_run([(1, "", "gh: HTTP 500"), (0, '{"ok": 1}', "")], lambda: read("x"))
        self.assertEqual((value, len(calls)), ({"ok": 1}, 2))

    def test_gives_up_after_attempts(self):
        read = mh.gh_reader("t", sleep=lambda s: None)
        with self.assertRaises(mh.ReadError):
            self.with_run([(1, "", "gh: HTTP 502")], lambda: read("x"))

    def test_404_is_final(self):
        read = mh.gh_reader("t", sleep=lambda s: None)
        orig = mh.subprocess.run
        run, calls = self.fake_run([(1, "", "gh: Not Found (HTTP 404)")])
        mh.subprocess.run = run
        try:
            with self.assertRaises(mh.NotFound):
                read("x")
        finally:
            mh.subprocess.run = orig
        self.assertEqual(len(calls), 1)

    def test_get_only(self):
        read = mh.gh_reader("t", sleep=lambda s: None)
        _, calls = self.with_run([(0, "{}", "")], lambda: read("x", paginate=True))
        self.assertEqual(calls[0][:4], ["gh", "api", "--method", "GET"])
        self.assertIn("--slurp", calls[0])


class WatchList(unittest.TestCase):
    def test_watchlist_shape(self):
        cfg = json.loads((ROOT / "monitor-health" / "watchlist.json").read_text())
        seen = set()
        for e in cfg["workflows"]:
            self.assertTrue({"repo", "workflow", "window_hours", "min_runs_24h", "owner", "why"} <= set(e), e)
            self.assertTrue(e["workflow"].endswith(".yml"))
            self.assertGreater(e["window_hours"], 0)
            self.assertGreaterEqual(e["min_runs_24h"], 0)
            key = (e["repo"], e["workflow"])
            self.assertNotIn(key, seen)
            seen.add(key)
            self.assertTrue(e["owner"].strip())
            self.assertNotEqual(e["owner"].strip().lower(), "engineer", e)
        self.assertNotIn((".github", "doc-auto-merge-sweep.yml"), seen)  # retired by Gate v3
        self.assertIn(("aaa-client-dashboard", "sync-linear-data.yml"), seen)
        self.assertNotIn((".github", "monitor-health.yml"), seen)  # cross-watched by the dashboard watchdog

    def test_alert_channels_configured(self):
        cfg = json.loads((ROOT / "monitor-health" / "watchlist.json").read_text())
        self.assertTrue(cfg["linear"]["team_id"] and cfg["linear"]["assignee_id"])
        self.assertRegex(cfg["slack_channel"], r"^C[A-Z0-9]{8,}$")  # a channel ID: chat.postMessage needs no lookup

    def test_named_owners_cover_gate_codex_and_reconciler(self):
        cfg = json.loads((ROOT / "monitor-health" / "watchlist.json").read_text())
        for block in (cfg["gate_health"], cfg["codex_blockers"]):
            self.assertNotEqual(block["owner"].strip().lower(), "engineer", block["name"] if "name" in block else "codex")
        self.assertNotEqual(cfg["owner"].strip().lower(), "engineer")
        self.assertEqual(cfg["owners"]["Brad Wilcox"], "4cb4ffe5-3ad6-49c0-a01f-fabdf83d1ab6")
        named = {e["owner"] for e in cfg["workflows"]} | {cfg["gate_health"]["owner"], cfg["codex_blockers"]["owner"], cfg["owner"]}
        self.assertIn("Brad Wilcox", named)

    def test_local_workflows_in_watchlist_exist(self):
        cfg = json.loads((ROOT / "monitor-health" / "watchlist.json").read_text())
        for e in cfg["workflows"]:
            if e["repo"] == ".github":
                self.assertTrue((ROOT / ".github" / "workflows" / e["workflow"]).exists(), e["workflow"])


class AgeAndOwners(unittest.TestCase):
    """GAAA-7660: first-seen persistence, 48h High priority, 7-day flag, dedup."""

    def finding(self, owner="Brad Wilcox", **kw):
        return mh.finding("last_run_failed", "r/a.yml", "failed", owner=owner, **kw)

    def seeded(self, hours_ago, owner="Brad Wilcox", **extra):
        row = self.finding(owner=owner, **extra)
        row["first_seen"] = mh.iso(NOW - dt.timedelta(hours=hours_ago))
        _, body = mh.render_issue([row], NOW, "run", True)
        issue = {"id": "i1", "n": 1, "url": "https://linear.app/acme/issue/OPS-1", "title": "t",
                 "body": body, "label": mh.LABEL, "state": "open"}
        return row, issue

    def test_first_seen_persists_across_runs(self):
        _, issue = self.seeded(10)
        fresh = self.finding()
        mh.stamp_first_seen([fresh], issue, NOW)
        self.assertEqual(fresh["first_seen"], mh.iso(NOW - dt.timedelta(hours=10)))
        self.assertAlmostEqual(fresh["age_hours"], 10, places=5)
        _, again = mh.render_issue([fresh], NOW, "run", True)
        restored = self.finding()
        mh.stamp_first_seen([restored], {"body": again}, NOW + dt.timedelta(hours=3))
        self.assertEqual(restored["first_seen"], mh.iso(NOW - dt.timedelta(hours=10)))
        self.assertAlmostEqual(restored["age_hours"], 13, places=5)

    def test_new_finding_starts_the_clock_now(self):
        fresh = self.finding()
        mh.stamp_first_seen([fresh], None, NOW)
        self.assertEqual(fresh["first_seen"], mh.iso(NOW))
        self.assertEqual(fresh["age_hours"], 0)
        self.assertNotIn("needs_owner_card", fresh)

    def test_render_shows_named_owner_and_age(self):
        row = self.finding(owner="Client Agent")
        mh.stamp_first_seen([row], None, NOW - dt.timedelta(hours=50))
        # stamp with no history starts at that clock; age against NOW is the display
        row["first_seen"] = mh.iso(NOW - dt.timedelta(hours=50))
        row["age_hours"] = 50
        text = mh.render_findings([row])
        self.assertIn("owner: Client Agent", text)
        self.assertIn("age 2d 2h", text)
        self.assertIn(row["first_seen"], text)
        _, body = mh.render_issue([row], NOW, "run", True)
        self.assertIn("Priority: High", body)
        self.assertIn("owner: Client Agent", body)
        self.assertIn("age 2d 2h", body)

    def test_priority_high_only_after_48_hours(self):
        young = self.finding()
        young["age_hours"] = 48
        self.assertEqual(mh.priority_for([young]), mh.PRIORITY_MEDIUM)
        old = self.finding()
        old["age_hours"] = 48.01
        self.assertEqual(mh.priority_for([old]), mh.PRIORITY_HIGH)
        accepted = self.finding(disposition="accepted")
        accepted["age_hours"] = 100
        self.assertEqual(mh.priority_for([accepted]), mh.PRIORITY_MEDIUM)

    def test_seven_day_flag_without_card_or_disposition(self):
        row = self.finding(owner="Roof Data")
        row["age_hours"] = 7 * 24
        mh.flag_aged(row)
        self.assertNotIn("needs_owner_card", row)
        row["age_hours"] = 7 * 24 + 0.1
        mh.flag_aged(row)
        self.assertTrue(row["needs_owner_card"])
        text = mh.render_findings([row])
        self.assertIn(">7d: needs a named owner card", text)
        self.assertIn("owner: Roof Data", text)

    def test_seven_day_accepted_or_owner_card_is_not_flagged(self):
        accepted = self.finding(disposition="accepted")
        accepted["age_hours"] = 200
        mh.flag_aged(accepted)
        self.assertNotIn("needs_owner_card", accepted)
        self.assertIn("accepted", mh.render_findings([accepted]))
        linked = self.finding()
        linked["age_hours"] = 200
        linked["owner_card"] = {"identifier": "GAAA-9", "url": "https://linear.app/acme/issue/GAAA-9"}
        mh.flag_aged(linked)
        self.assertNotIn("needs_owner_card", linked)
        self.assertIn("GAAA-9", mh.render_findings([linked]))

    def test_existing_card_is_linked_and_not_duplicated(self):
        row = self.finding(owner="AIOS")
        marker = mh.owner_marker(row["key"])
        cards = [{"id": "c1", "identifier": "GAAA-42", "url": "https://linear.app/acme/issue/GAAA-42",
                  "body": f"<!-- {marker} -->", "state": "started"}]
        row["age_hours"] = 200
        mh.link_existing_cards([row], cards)
        self.assertEqual(row["owner_card"]["identifier"], "GAAA-42")
        self.assertNotIn("needs_owner_card", row)
        alerts = FakeAlerts()
        alerts.owner_cards = cards
        _, issue = self.seeded(24 * 8, owner="AIOS")
        alerts.issues.append(issue)
        fresh = self.finding(owner="AIOS")
        mh.deliver([fresh], tracker=alerts, post=alerts.post, slack_channel="", run_url="run",
                   now=NOW, dry_run=False, log=lambda s: None)
        self.assertIn("GAAA-42", issue["body"])
        self.assertFalse(any(op[1] == mh.OWNER_LABEL for op in alerts.ops))
        self.assertEqual(issue["priority"], mh.PRIORITY_HIGH)

    def test_closed_owner_card_marks_the_finding_closed(self):
        row = self.finding()
        row["first_seen"] = mh.iso(NOW - dt.timedelta(days=10))
        row["age_hours"] = 200
        marker = mh.owner_marker(row["key"])
        cards = [{"identifier": "GAAA-7", "url": "https://linear.app/acme/issue/GAAA-7",
                  "body": f"<!-- {marker} -->", "state": "completed",
                  "closed_at": mh.iso(NOW - dt.timedelta(hours=3))}]
        mh.link_existing_cards([row], cards)
        self.assertEqual(row["disposition"], "closed")
        self.assertNotIn("needs_owner_card", row)
        self.assertEqual(mh.priority_for([row]), mh.PRIORITY_MEDIUM)

    def test_marker_is_hex_and_matches_the_whole_token(self):
        key = "last_run_failed:r/a.yml"
        short = "gate_check_missing:app#1"
        longer = "gate_check_missing:app#10"
        marker = mh.owner_marker(key)
        self.assertTrue(marker.startswith(mh.OWNER_CARD_MARKER))
        self.assertNotRegex(marker[len(mh.OWNER_CARD_MARKER):], r"[^0-9a-f]")
        # The shorter key's hex is a prefix of the longer key's hex, which is
        # why the match has to be the whole token.
        self.assertTrue(longer.encode().hex().startswith(short.encode().hex()))
        self.assertNotEqual(short.encode().hex(), longer.encode().hex())

        def aged(finding_key):
            row = self.finding(key=finding_key)
            row["first_seen"] = mh.iso(NOW - dt.timedelta(days=10))
            row["age_hours"] = 240
            return row

        # Linear escapes `_` in a raw key, so a comment that still holds the
        # raw text does not match. The hex token does, even beside escaped text.
        escaped = "<!-- monitor-health-owner-key:last\\_run\\_failed:r/a.yml -->"
        missed = aged(key)
        mh.link_existing_cards([missed], [{"identifier": "GAAA-1", "body": escaped, "state": "started"}])
        self.assertNotIn("owner_card", missed)
        self.assertTrue(missed.get("needs_owner_card"))

        hit = aged(key)
        body = f"see last\\_run\\_failed\n<!-- {marker} -->"
        mh.link_existing_cards([hit], [{"identifier": "GAAA-2", "body": body, "state": "started"}])
        self.assertEqual(hit["owner_card"]["identifier"], "GAAA-2")

        # repo#1 must not link the card opened for repo#10.
        prefix = aged(short)
        mh.link_existing_cards([prefix], [{
            "identifier": "GAAA-10", "body": f"<!-- {mh.owner_marker(longer)} -->", "state": "started"}])
        self.assertNotIn("owner_card", prefix)
        self.assertTrue(prefix.get("needs_owner_card"))
        exact = aged(longer)
        mh.link_existing_cards([exact], [{
            "identifier": "GAAA-10", "body": f"<!-- {mh.owner_marker(longer)} -->", "state": "started"}])
        self.assertEqual(exact["owner_card"]["identifier"], "GAAA-10")

    def test_already_linked_card_is_refreshed_when_closed(self):
        row = self.finding()
        row["first_seen"] = mh.iso(NOW - dt.timedelta(days=10))
        row["age_hours"] = 240
        row["owner_card"] = {"identifier": "GAAA-9", "url": "https://linear.app/acme/issue/GAAA-9"}
        marker = mh.owner_marker(row["key"])
        cards = [{"identifier": "GAAA-9", "url": "https://linear.app/acme/issue/GAAA-9",
                  "body": f"<!-- {marker} -->", "state": "completed",
                  "closed_at": mh.iso(NOW - dt.timedelta(hours=2))}]
        mh.link_existing_cards([row], cards)
        self.assertEqual(row["disposition"], "closed")
        self.assertEqual(row["owner_card"]["identifier"], "GAAA-9")
        self.assertEqual(mh.priority_for([row]), mh.PRIORITY_MEDIUM)

        canceled = self.finding()
        canceled["first_seen"] = row["first_seen"]
        canceled["age_hours"] = 240
        canceled["owner_card"] = {"identifier": "GAAA-8"}
        canceled["disposition"] = "closed"
        mh.link_existing_cards([canceled], [{
            "identifier": "GAAA-8", "body": f"<!-- {mh.owner_marker(canceled['key'])} -->",
            "state": "started"}])
        self.assertNotIn("disposition", canceled)

        # A close Linear reports without a timestamp still counts when it is
        # the card this incident already linked.
        quiet = self.finding()
        quiet["first_seen"] = row["first_seen"]
        quiet["age_hours"] = 240
        quiet["owner_card"] = {"identifier": "GAAA-6"}
        mh.link_existing_cards([quiet], [{
            "identifier": "GAAA-6", "body": f"<!-- {mh.owner_marker(quiet['key'])} -->",
            "state": "canceled"}])
        self.assertEqual(quiet["disposition"], "closed")

    def test_closing_a_linked_card_clears_high_priority_on_the_next_run(self):
        alerts = FakeAlerts()
        _, issue = self.seeded(24 * 8, owner="Brad Wilcox", owner_id="user-brad")
        alerts.issues.append(issue)
        mh.deliver([self.finding(owner="Brad Wilcox", owner_id="user-brad")], tracker=alerts, post=alerts.post,
                   slack_channel="", run_url="run", now=NOW, dry_run=False, log=lambda s: None)
        self.assertEqual(issue["priority"], mh.PRIORITY_HIGH)
        owned = alerts.owner_cards[0]
        owned["state"] = "completed"
        owned["closed_at"] = mh.iso(NOW)
        mh.deliver([self.finding(owner="Brad Wilcox", owner_id="user-brad")], tracker=alerts, post=alerts.post,
                   slack_channel="", run_url="run", now=NOW, dry_run=False, log=lambda s: None)
        self.assertEqual(issue["priority"], mh.PRIORITY_MEDIUM)
        self.assertIn("closed", issue["body"])
        self.assertEqual(len(alerts.owner_cards), 1)

    def test_historical_closed_card_does_not_silence_a_recurrence(self):
        row = self.finding()
        row["first_seen"] = mh.iso(NOW - dt.timedelta(hours=1))
        row["age_hours"] = 240
        row["owner_card"] = {"identifier": "GAAA-OLD"}
        marker = mh.owner_marker(row["key"])
        cards = [{"identifier": "GAAA-OLD", "url": "https://linear.app/acme/issue/GAAA-OLD",
                  "body": f"<!-- {marker} -->", "state": "completed",
                  "closed_at": mh.iso(NOW - dt.timedelta(days=40)),
                  "updated_at": mh.iso(NOW)}]
        mh.link_existing_cards([row], cards)
        self.assertNotIn("disposition", row)
        self.assertNotIn("owner_card", row)
        self.assertTrue(row["needs_owner_card"])
        self.assertEqual(mh.priority_for([row]), mh.PRIORITY_HIGH)

    def test_all_clear_skips_owner_card_lookup(self):
        alerts = FakeAlerts()
        alerts.fail["owner_cards"] = mh.ReadError("should not be called")
        _, issue = self.seeded(1)
        alerts.issues.append(issue)
        mh.deliver([], tracker=alerts, post=alerts.post, slack_channel="", run_url="run",
                   now=NOW, dry_run=False, log=lambda s: None)
        self.assertEqual(issue["state"], "closed")

    def test_carried_finding_is_assigned_from_the_owners_map(self):
        alerts = FakeAlerts()
        old = mh.finding("last_run_failed", "r/kept.yml", "failed", owner="Brad Wilcox")
        old["first_seen"] = mh.iso(NOW - dt.timedelta(days=8))
        _, body = mh.render_issue([old], NOW, "run", True)
        issue = {"id": "i1", "n": 1, "url": "https://linear.app/acme/issue/OPS-1", "title": "t",
                 "body": body, "label": mh.LABEL, "state": "open"}
        alerts.issues.append(issue)
        fresh = mh.finding("read_error", "reconciler", "reads failed", owner="DevOps")
        mh.deliver([fresh], tracker=alerts, post=alerts.post, slack_channel="", run_url="run",
                   now=NOW, dry_run=False, log=lambda s: None, incomplete=True,
                   owners={"Brad Wilcox": "user-brad"})
        owned = [i for i in alerts.issues if i["label"] == mh.OWNER_LABEL]
        self.assertEqual(len(owned), 1)
        self.assertEqual(owned[0]["assignee"], "user-brad")
        self.assertIn("r/kept.yml", owned[0]["title"])

    def test_seven_day_opens_one_owner_card_assigned_to_the_named_user(self):
        alerts = FakeAlerts()
        _, issue = self.seeded(24 * 8, owner="Brad Wilcox", owner_id="user-brad")
        alerts.issues.append(issue)
        fresh = self.finding(owner="Brad Wilcox", owner_id="user-brad")
        mh.deliver([fresh], tracker=alerts, post=alerts.post, slack_channel="", run_url="run",
                   now=NOW, dry_run=False, log=lambda s: None)
        owned = [i for i in alerts.issues if i["label"] == mh.OWNER_LABEL]
        self.assertEqual(len(owned), 1)
        self.assertEqual(owned[0]["assignee"], "user-brad")
        self.assertIn("Brad Wilcox", owned[0]["title"])
        self.assertIn(mh.owner_marker(fresh["key"]), owned[0]["body"])
        self.assertIn(owned[0]["identifier"], issue["body"])
        alerts.ops.clear()
        again = self.finding(owner="Brad Wilcox", owner_id="user-brad")
        mh.deliver([again], tracker=alerts, post=alerts.post, slack_channel="", run_url="run",
                   now=NOW, dry_run=False, log=lambda s: None)
        self.assertEqual(len([i for i in alerts.issues if i["label"] == mh.OWNER_LABEL]), 1)

    def test_dry_run_renders_owner_and_age_without_writes(self):
        alerts = FakeAlerts()
        _, issue = self.seeded(30, owner="Founder")
        alerts.issues.append(issue)
        fresh = self.finding(owner="Founder")
        out = []
        mh.deliver([fresh], tracker=alerts, post=alerts.post, slack_channel="C123", run_url="run",
                   now=NOW, dry_run=True, log=out.append)
        self.assertEqual(alerts.ops, [])
        self.assertEqual(alerts.posts, [])
        rendered = "\n".join(out)
        self.assertIn("owner: Founder", rendered)
        self.assertIn("age", rendered)
        self.assertIn("since " + mh.iso(NOW - dt.timedelta(hours=30)), rendered)
        self.assertIn("Priority: Medium", rendered)

    def test_deliver_sets_medium_priority_for_a_young_finding(self):
        alerts = FakeAlerts()
        mh.deliver([self.finding(owner="DevOps")], tracker=alerts, post=alerts.post, slack_channel="",
                   run_url="run", now=NOW, dry_run=False, log=lambda s: None)
        self.assertEqual(alerts.issues[0]["priority"], mh.PRIORITY_MEDIUM)
        self.assertIn("owner: DevOps", alerts.issues[0]["body"])
        self.assertIn("age 0m", alerts.issues[0]["body"])

    def test_lookup_failure_does_not_open_a_card(self):
        alerts = FakeAlerts()
        alerts.fail["owner_cards"] = mh.ReadError("Linear owner-card lookup: down")
        _, issue = self.seeded(24 * 9, owner="Client Agent")
        alerts.issues.append(issue)
        out = []
        with self.assertRaises(mh.AlertError):
            mh.deliver([self.finding(owner="Client Agent")], tracker=alerts, post=alerts.post, slack_channel="",
                       run_url="run", now=NOW, dry_run=False, log=out.append)
        # Lookup failed before any create, so the rolling card is still updated and the finding stays flagged.
        self.assertTrue(any("owner-card lookup failed" in line for line in out))
        self.assertIn(">7d: needs a named owner card", issue["body"])
        self.assertFalse(any(op[1] == mh.OWNER_LABEL for op in alerts.ops))


class ForcedFailureDryRun(unittest.TestCase):
    """Mock a failed scheduled run and render the rolling card. No Linear or Slack writes."""

    def test_canary_failure_names_owner_and_age(self):
        cfg = json.loads((ROOT / "monitor-health" / "watchlist.json").read_text())
        entry = next(e for e in cfg["workflows"] if e["workflow"] == "monitor-health-canary.yml")
        cfg["org"] = ORG
        cfg["workflows"] = [entry]
        cfg.pop("gate_health", None)
        cfg.pop("codex_blockers", None)
        routes = wf_routes(".github", "monitor-health-canary.yml", runs=[run(9, 1, "failure")], count=20)
        alerts = FakeAlerts()
        out = []
        import tempfile
        cfg_path = pathlib.Path(tempfile.mkdtemp()) / "w.json"
        cfg_path.write_text(json.dumps(cfg))
        rc = mh.main(["--config", str(cfg_path)], read=FakeRead(routes), tracker=alerts, post=alerts.post,
                     now=NOW, sleep=no_sleep, env={"DRY_RUN": "true", "RUN_URL": "https://run/forced"},
                     out=out.append)
        self.assertEqual(rc, 0)
        self.assertEqual(alerts.ops, [])
        self.assertEqual(alerts.posts, [])
        rendered = "\n".join(out)
        self.assertIn(f"owner: {entry['owner']}", rendered)
        self.assertNotIn("owner: Engineer", rendered)
        self.assertIn("age 0m", rendered)
        self.assertIn("Priority: Medium", rendered)
        self.assertIn("monitor-health-canary.yml", rendered)


if __name__ == "__main__":
    unittest.main()
