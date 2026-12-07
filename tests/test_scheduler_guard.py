"""Offline regression tests for the authenticated GH Actions schedule guardian."""
import base64
import datetime as dt
import json
import re
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import scheduler_guard as guard


UTC = dt.timezone.utc
NOW = dt.datetime(2026, 10, 8, 15, 0, tzinfo=UTC)


def timestamp(minutes_ago):
    return (NOW - dt.timedelta(minutes=minutes_ago)).isoformat().replace("+00:00", "Z")


def report(age):
    return {
        "schema_version": 8, "timestamp": timestamp(age),
        "verified_events": 344, "status": "OK", "provider_observations": 38,
    }


def run(minutes_ago, status="completed", branch="main"):
    return {
        "status": status, "head_branch": branch,
        "created_at": timestamp(minutes_ago),
        "html_url": "https://github.com/example/repo/actions/runs/42",
    }


class FakeApi:
    def __init__(self, latest, runs, next_report=None, next_runs=None):
        self.latest = latest
        self.runs = runs
        self.next_report = next_report
        self.next_runs = next_runs
        self.calls = []
    def call(self, path, payload=None):
        self.calls.append((path, payload))
        if path.endswith("contents/data/report.json?ref=main"):
            reads = sum(p.endswith("contents/data/report.json?ref=main")
                        for p, _ in self.calls)
            current = (self.next_report if reads > 1 and
                       self.next_report is not None else self.latest)
            return {
                "encoding": "base64",
                "content": base64.b64encode(json.dumps(current).encode()).decode(),
            }
        if path.endswith("actions/workflows/lab.yml/runs?per_page=40"):
            reads = sum(p.endswith("actions/workflows/lab.yml/runs?per_page=40")
                        for p, _ in self.calls)
            current = (self.next_runs if reads > 1 and
                       self.next_runs is not None else self.runs)
            return {"total_count": len(current), "workflow_runs": current}
        if "/actions/runs/" in path and path.endswith("/jobs?per_page=40"):
            run_id = int(path.split("/actions/runs/")[1].split("/")[0])
            selected = next((item for item in self.runs
                             if item.get("id") == run_id), None)
            if selected is None:
                raise AssertionError("unknown workflow run for jobs lookup")
            if selected.get("job_started_at"):
                return {"jobs": [{"status": "in_progress",
                                  "started_at": selected["job_started_at"]}]}
            return {"jobs": [{"status": "queued", "started_at": None}]}
        if path.endswith("actions/workflows/lab.yml/dispatches"):
            if payload != {"ref": "main"}:
                raise AssertionError("unexpected dispatch arguments")
            return None
        raise AssertionError("Unexpected endpoint: " + path)


class GuardianTests(unittest.TestCase):
    def test_three_native_cron_clocks_are_staggered(self):
        root = Path(__file__).resolve().parents[1] / ".github" / "workflows"
        expected = {
            "lab.yml": [6, 16, 26, 36, 46, 56],
            "health.yml": [8, 18, 28, 38, 48, 58],
            "rescue.yml": [3, 13, 23, 33, 43, 53],
        }
        seen = set()
        for filename, minutes in expected.items():
            content = (root / filename).read_text(encoding="utf-8")
            match = re.search(r"cron: '([0-9,]+) [*] [*] [*] [*]'", content)
            self.assertIsNotNone(match, filename)
            observed = [int(x) for x in match.group(1).split(",")]
            self.assertEqual(observed, minutes)
            self.assertEqual(len(observed), len(set(observed)))
            for index in range(len(observed)):
                self.assertEqual((observed[(index+1) % len(observed)] -
                                  observed[index]) % 60, 10)
                self.assertNotIn(observed[index], seen)
                seen.add(observed[index])
        self.assertEqual(len(seen), 18)

    def test_fallback_clock_shares_original_guardian_mutex(self):
        root=Path(__file__).resolve().parents[1] / ".github" / "workflows"
        text=(root / "paper-sampling-backstop.yml").read_text(encoding="utf-8")
        self.assertIn("cron: '05,35 * * * *'",text)
        self.assertIn("group: schedule-guardian-main",text)
        self.assertIn("cancel-in-progress: false",text)
        self.assertIn("python audit.py",text)
        self.assertIn("scheduler_guard.py --recover --threshold-minutes 14",text)
        self.assertIn("actions: write",text)
        self.assertIn("contents: read",text)
        self.assertNotIn("  pull_request:",text)
        self.assertNotIn("engine.py --count",text)
        self.assertNotIn("git push",text)
        self.assertNotIn("place order",text)
        for name in ("lab.yml","health.yml","rescue.yml"):
            source=(root / name).read_text(encoding="utf-8")
            self.assertNotIn("cron: '05,35 * * * *'",source)

    def test_recovery_workflows_share_lease_and_ignore_foreign_pull_requests(self):
        root = Path(__file__).resolve().parents[1] / ".github" / "workflows"
        for filename in ("health.yml", "rescue.yml"):
            with self.subTest(filename=filename):
                s = (root / filename).read_text(encoding="utf-8")
                self.assertIn("group: schedule-guardian-main", s)
                self.assertIn("cancel-in-progress: false", s)
                self.assertIn("actions: write", s)
                self.assertIn("contents: read", s)
                self.assertIn("ref: main", s)
                self.assertIn("    branches: [main]", s)
                self.assertIn("head_repository.full_name == github.repository", s)
                self.assertIn("github.event.workflow_run.event != 'pull_request'", s)
                self.assertIn("scheduler_guard.py --recover --threshold-minutes 14", s)
                self.assertIn("--status-file /tmp/lab-guardian.json",s)
                self.assertIn("--guardian-state-file /tmp/lab-guardian.json",s)
                # Health must validate the SAME newly committed main history
                # inspected by the guardian API, not an older runner checkout.
                self.assertIn("git fetch --quiet origin main", s)
                self.assertIn("git reset --hard FETCH_HEAD", s)
                self.assertIn("python health.py --max-hours 1.25", s)
                self.assertNotIn("  pull_request:", s)
        paper = (root / "lab.yml").read_text(encoding="utf-8")
        self.assertIn("group: continuous-canonical-paper-ledger", paper)
        self.assertIn("cancel-in-progress: false", paper)
        self.assertIn("workflow_dispatch:", paper)

    def test_handoff_fills_an_actual_missing_successor_below_ninety(self):
        original=report(8)
        original["scheduling_diagnostics"]={
            "recent_observed_intervals":72,
            "estimated_10m_slot_coverage":0.80}
        last=run(195)
        last.update(id=123,conclusion="success",updated_at=timestamp(3))
        api=FakeApi(original,[last])
        state=guard.execute("0xzein-eth/crypto-strategy-lab",api,NOW,
                            allow_dispatch=True,handoff_run_id=123)
        self.assertEqual(state["status"],"HANDOFF_DISPATCHED")
        self.assertTrue(state["handoff_requested"])
        self.assertEqual(len(api.calls),5)
        self.assertEqual(api.calls[-1][1],{"ref":"main"})

    def test_handoff_continues_after_good_coverage_to_avoid_cron_restart_gap(self):
        base=report(8)
        base["scheduling_diagnostics"]={
            "recent_observed_intervals":72,
            "estimated_10m_slot_coverage":0.995}
        last=run(195)
        last.update(id=321,conclusion="success",updated_at=timestamp(3))
        api=FakeApi(base,[last])
        state=guard.execute("0xzein-eth/crypto-strategy-lab",api,NOW,
                            allow_dispatch=True,handoff_run_id=321)
        self.assertEqual(state["status"],"HANDOFF_DISPATCHED")
        self.assertEqual(len(api.calls),5)

    def test_handoff_never_dispatches_without_independent_conditions(self):
        base=report(8)
        base["scheduling_diagnostics"]={
            "recent_observed_intervals":72,
            "estimated_10m_slot_coverage":0.80}
        recent=run(195)
        recent.update(id=123,conclusion="success",updated_at=timestamp(3))
        situations=[
            (base,[recent],999),
            (dict(base,scheduling_diagnostics={
                "recent_observed_intervals":3,
                "estimated_10m_slot_coverage":0.995}),[recent],123),
            (dict(base,scheduling_diagnostics={
                "recent_observed_intervals":72,
                "estimated_10m_slot_coverage":None}),[recent],123),
            (report(8),[recent],123),
            (base,[dict(recent,conclusion="failure")],123),
            (base,[dict(recent,updated_at=timestamp(30))],123),
            (base,[recent,dict(run(1,"queued"),id=124)],123),
            (base,[recent,dict(run(1,"in_progress"),id=124)],123),
            (base,[dict(recent,head_branch="feature/bad")],123),
            (base,[recent,dict(run(5),id=124,conclusion="success",
                               updated_at=timestamp(2))],123),
        ]
        for snapshot,runs,ident in situations:
            with self.subTest(ident=ident,runs=runs):
                api=FakeApi(snapshot,runs)
                state=guard.execute("0xzein-eth/crypto-strategy-lab",api,NOW,
                                    allow_dispatch=True,handoff_run_id=ident)
                self.assertFalse(state["recovery_requested"])
                # Active runs require one authoritative Jobs API lookup to
                # distinguish runner execution from concurrency-queue delay.
                expected_calls = 3 if any(
                    item.get("status") == "in_progress" and
                    item.get("head_branch") == "main" and
                    isinstance(item.get("id"), int) for item in runs) else 2
                self.assertEqual(len(api.calls), expected_calls)

    def test_handoff_second_read_blocks_new_queued_runner(self):
        original=report(7)
        original["scheduling_diagnostics"]={
            "recent_observed_intervals":72,
            "estimated_10m_slot_coverage":0.80}
        last=run(194)
        last.update(id=123,conclusion="success",updated_at=timestamp(2))
        next_run=dict(run(1,"queued"),id=124)
        api=FakeApi(original,[last],next_runs=[next_run,last])
        state=guard.execute("0xzein-eth/crypto-strategy-lab",api,NOW,
                            allow_dispatch=True,handoff_run_id=123)
        self.assertEqual(state["status"],"IN_FLIGHT")
        self.assertTrue(state["recheck_prevented_duplicate"])
        self.assertEqual(len(api.calls),4)

    def test_healthy_report_never_dispatches(self):
        api = FakeApi(report(8), [])
        state = guard.execute("0xzein-eth/crypto-strategy-lab",
                              api, NOW, allow_dispatch=True)
        self.assertEqual(state["status"], "HEALTHY")
        self.assertFalse(state["recovery_requested"])
        self.assertEqual(len(api.calls), 2)

    def test_older_report_requests_one_dispatch_and_only_to_main(self):
        api = FakeApi(report(40), [run(65)])
        state = guard.execute("0xzein-eth/crypto-strategy-lab",
                              api, NOW, allow_dispatch=True)
        self.assertEqual(state["status"], "RECOVERY_DISPATCHED")
        self.assertTrue(state["recovery_requested"])
        self.assertEqual(len(api.calls), 5)
        self.assertEqual(api.calls[-1], (
            "/repos/0xzein-eth/crypto-strategy-lab/actions/workflows/lab.yml/dispatches",
            {"ref": "main"}))
        self.assertIn("NOT YET CONFIRMED", state["reason"])

    def test_race_fresh_report_prevents_duplicate_dispatch(self):
        api = FakeApi(report(45), [run(65)], next_report=report(2))
        state = guard.execute("0xzein-eth/crypto-strategy-lab",
                              api, NOW, allow_dispatch=True)
        self.assertEqual(state["status"], "HEALTHY")
        self.assertTrue(state["recheck_prevented_duplicate"])
        self.assertFalse(state["recovery_requested"])
        self.assertEqual(len(api.calls), 4)

    def test_race_new_running_primary_prevents_duplicate_dispatch(self):
        api = FakeApi(report(45), [run(65)],
                      next_runs=[run(1, "in_progress"), run(65)])
        state = guard.execute("0xzein-eth/crypto-strategy-lab",
                              api, NOW, allow_dispatch=True)
        self.assertEqual(state["status"], "IN_FLIGHT")
        self.assertTrue(state["recheck_prevented_duplicate"])
        self.assertEqual(len(api.calls), 4)

    def test_in_flight_worker_does_not_mask_a_stale_market_observation(self):
        api=FakeApi(report(46),[run(50,"in_progress")])
        state=guard.execute("0xzein-eth/crypto-strategy-lab",api,NOW,
                            allow_dispatch=True,threshold_minutes=14)
        self.assertEqual(state["status"],"IN_FLIGHT")
        self.assertTrue(state["observation_gap_alert"])
        self.assertFalse(state["market_data_fresh"])
        self.assertFalse(state["recovery_requested"])
        self.assertEqual(len(api.calls),2)
        # Fresh report remains healthy regardless of workflow age.
        fresh=guard.execute("0xzein-eth/crypto-strategy-lab",
            FakeApi(report(4),[run(50,"in_progress")]),NOW,
            allow_dispatch=True,threshold_minutes=14)
        self.assertFalse(fresh["observation_gap_alert"])
        self.assertTrue(fresh["market_data_fresh"])

    def test_guardian_does_not_dispatch_an_active_job(self):
        for status in ("queued", "in_progress", "waiting", "pending", "requested"):
            with self.subTest(status=status):
                api = FakeApi(report(50), [run(4, status)])
                result = guard.execute("0xzein-eth/crypto-strategy-lab",
                                       api, NOW, allow_dispatch=True)
                self.assertEqual(result["status"], "IN_FLIGHT")
                self.assertEqual(len(api.calls), 2)

    def test_active_job_runtime_excludes_time_waiting_for_hosted_runner(self):
        queued_for_hours = run(300, "in_progress")
        queued_for_hours.update(id=777, job_started_at=timestamp(30))
        api = FakeApi(report(50), [queued_for_hours])
        state = guard.execute("0xzein-eth/crypto-strategy-lab", api, NOW,
                              allow_dispatch=True)
        self.assertEqual(state["status"], "IN_FLIGHT")
        self.assertEqual(state["pending_age_minutes"], 30)
        self.assertEqual(state["workflow_created_age_minutes"], 300)
        self.assertEqual(state["workflow_elapsed_basis"], "job_started_at")
        self.assertFalse(state["recovery_requested"])

    def test_queued_workflow_is_not_mislabeled_as_a_stuck_worker(self):
        queued_for_hours = run(300, "in_progress")
        queued_for_hours["id"] = 778
        api = FakeApi(report(300), [queued_for_hours])
        state = guard.execute("0xzein-eth/crypto-strategy-lab", api, NOW,
                              allow_dispatch=True)
        self.assertEqual(state["status"], "IN_FLIGHT")
        self.assertTrue(state["queue_delay_alert"])
        self.assertTrue(state["observation_gap_alert"])
        self.assertEqual(state["workflow_elapsed_basis"], "created_at")
        self.assertFalse(state["recovery_requested"])

    def test_active_job_is_stuck_only_after_runtime_threshold(self):
        actually_running_too_long = run(400, "in_progress")
        actually_running_too_long.update(id=779, job_started_at=timestamp(235))
        api = FakeApi(report(255), [actually_running_too_long])
        with self.assertRaisesRegex(RuntimeError, "STUCK_RUN"):
            guard.execute("0xzein-eth/crypto-strategy-lab", api, NOW,
                          allow_dispatch=True)
        self.assertEqual(len(api.calls), 3)

    def test_stuck_active_job_is_detected_not_duplicated(self):
        actually_running = run(300, "in_progress")
        actually_running.update(id=780, job_started_at=timestamp(235))
        api = FakeApi(report(255), [actually_running])
        with self.assertRaisesRegex(RuntimeError, "STUCK_RUN"):
            guard.execute("0xzein-eth/crypto-strategy-lab",
                          api, NOW, allow_dispatch=True)
        self.assertEqual(len(api.calls), 3)

    def test_bounded_recovery_window_is_not_mistaken_for_stuck_job(self):
        # Recovery window can intentionally run six ten-minute observations.
        for elapsed in (44, 61, 86, 99, 160, 220, 229):
            with self.subTest(elapsed_minutes=elapsed):
                api = FakeApi(report(110), [run(elapsed, "in_progress")])
                state = guard.execute("0xzein-eth/crypto-strategy-lab",
                                      api, NOW, allow_dispatch=True)
                self.assertEqual(state["status"], "IN_FLIGHT")
                self.assertFalse(state["recovery_requested"])
                self.assertEqual(len(api.calls), 2)

    def test_long_queued_run_is_reported_but_never_duplicated(self):
        api = FakeApi(report(250), [run(241, "queued")])
        state = guard.execute("0xzein-eth/crypto-strategy-lab",
                              api, NOW, allow_dispatch=True)
        self.assertEqual(state["status"], "IN_FLIGHT")
        self.assertTrue(state["queue_delay_alert"])
        self.assertTrue(state["observation_gap_alert"])
        self.assertFalse(state["recovery_requested"])
        self.assertEqual(len(api.calls), 2)

    def test_recent_completed_run_has_cooldown_even_if_failed(self):
        for status in ("completed",):
            api = FakeApi(report(36), [run(5, status)])
            result = guard.execute("0xzein-eth/crypto-strategy-lab",
                                   api, NOW, allow_dispatch=True)
            self.assertEqual(result["status"], "COOLDOWN")
            self.assertFalse(result["recovery_requested"])
            self.assertEqual(len(api.calls), 2)

    def test_non_main_runs_cannot_block_recovery(self):
        api = FakeApi(report(41), [run(1, "in_progress", branch="feature/test")])
        state = guard.execute("0xzein-eth/crypto-strategy-lab",
                              api, NOW, allow_dispatch=True)
        self.assertEqual(state["status"], "RECOVERY_DISPATCHED")

    def test_read_only_mode_reports_need_for_recovery_without_side_effects(self):
        api = FakeApi(report(35), [run(60)])
        result = guard.execute("0xzein-eth/crypto-strategy-lab",
                               api, NOW, allow_dispatch=False)
        self.assertEqual(result["status"], "NEEDS_DISPATCH")
        self.assertEqual(len(api.calls), 2)

    def test_clock_future_rejected_without_dispatch(self):
        with self.assertRaisesRegex(ValueError, "CLOCK_INTEGRITY"):
            guard.evaluate(report(-10), [], NOW)

    def test_malformed_repo_or_report_rejected(self):
        api = FakeApi(report(50), [])
        with self.assertRaisesRegex(ValueError, "invalid GITHUB_REPOSITORY"):
            guard.execute("../evil", api, NOW, allow_dispatch=True)
        self.assertEqual(api.calls, [])
        for bad in ({"schema_version": 7, "timestamp": timestamp(50),
                     "verified_events": 344},
                    {"schema_version": 8, "timestamp": timestamp(50),
                     "verified_events": 0}):
            bad_api = FakeApi(bad, [])
            with self.assertRaisesRegex(ValueError, "INTEGRITY_FAILURE"):
                guard.execute("0xzein-eth/crypto-strategy-lab", bad_api,
                              NOW, allow_dispatch=True)
            self.assertEqual(len(bad_api.calls), 1)

    def test_missing_token_rejected_without_printing_secret(self):
        with self.assertRaisesRegex(RuntimeError, "AUTH_REQUIRED"):
            guard.GithubAPI("")
        self.assertFalse("my-secret" in str(guard.GithubAPI("my-secret")))

    def test_empty_runners_is_allowed_when_report_stale(self):
        api = FakeApi(report(37), [])
        result = guard.execute("0xzein-eth/crypto-strategy-lab",
                               api, NOW, allow_dispatch=True)
        self.assertEqual(result["status"], "RECOVERY_DISPATCHED")

    def test_bad_workflow_metadata_fails_closed(self):
        api = FakeApi(report(40), [{"head_branch": "main", "status": "completed"}])
        with self.assertRaisesRegex(ValueError, "DATA_INVALID"):
            guard.execute("0xzein-eth/crypto-strategy-lab", api,
                          NOW, allow_dispatch=True)
        self.assertEqual(len(api.calls), 2)


if __name__ == "__main__":
    unittest.main()
