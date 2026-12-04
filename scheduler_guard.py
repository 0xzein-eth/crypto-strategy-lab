#!/usr/bin/env python3
"""Independent, auditable GitHub Actions schedule guardian (paper only).

Reads the current DEFAULT-BRANCH canonical report through the GitHub API,
checks the paper workflow's queue, and requests at most one authenticated
workflow_dispatch when a real observation is overdue.

The guardian never calls an exchange, writes the event ledger, or guesses
historical prices. A *GitHub* scheduler outage can still stop BOTH clocks.
"""
import argparse
import base64
import binascii
import datetime as dt
import json
import os
import re
from pathlib import Path
import urllib.error
import urllib.request

WORKFLOW = "lab.yml"
MAX_REPORT_AGE_MINUTES = 25
RECENT_RUN_COOLDOWN_MINUTES = 12
# Paper workflow can intentionally run up to 18x10min recovery observations.
# Its Actions job timeout is 210min; allow runner-queue overhead and only
# treat an active job as stuck beyond 230min. Queued time is included.
PENDING_RUN_ALERT_MINUTES = 230
BASE = "https://api.github.com"
UTC = dt.timezone.utc
REPOSITORY_RE = re.compile(r"^[a-zA-Z0-9_][a-zA-Z0-9_.-]*/[a-zA-Z0-9_][a-zA-Z0-9_.-]*$")


def utc(value):
    """Strictly parse GitHub/report ISO datetimes without interpreting local time."""
    if not isinstance(value, str):
        raise ValueError("DATA_INVALID: timestamp must be a string")
    parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("CLOCK_INTEGRITY: timestamp missing timezone")
    return parsed.astimezone(UTC)


def minutes_since(stamp, now):
    diff = (now - utc(stamp)).total_seconds() / 60
    if diff < -5:
        raise ValueError("CLOCK_INTEGRITY: timestamp is in the future")
    return round(diff, 3)


def decode_report(doc):
    """The authoritative report is fetched from main, not a stale checkout."""
    if not isinstance(doc, dict) or doc.get("encoding") != "base64":
        raise ValueError("DATA_INVALID: expected base64 GitHub contents response")
    try:
        content = base64.b64decode(doc["content"], validate=False)
        report = json.loads(content.decode("utf-8"))
    except (KeyError, TypeError, ValueError, UnicodeDecodeError,
            binascii.Error, json.JSONDecodeError) as exc:
        raise ValueError("DATA_INVALID: cannot decode authoritative report") from exc
    if (not isinstance(report, dict) or report.get("schema_version") != 8
            or not isinstance(report.get("timestamp"), str)
            or not isinstance(report.get("verified_events"), int)
            or report["verified_events"] <= 0):
        raise ValueError("INTEGRITY_FAILURE: unexpected canonical paper report")
    return report


def evaluate(report, workflow_runs, now, threshold_minutes=MAX_REPORT_AGE_MINUTES,
             cooldown_minutes=RECENT_RUN_COOLDOWN_MINUTES):
    """Pure decision function, independent of all clocks, network, and tokens."""
    if now.tzinfo is None:
        raise ValueError("CLOCK_INTEGRITY: naive guardian clock")
    if not 5 <= threshold_minutes <= 120 or not 1 <= cooldown_minutes <= 60:
        raise ValueError("DATA_INVALID: unsafe scheduler parameter")
    if not isinstance(workflow_runs, list):
        raise ValueError("DATA_INVALID: missing workflow run list")
    age = minutes_since(report["timestamp"], now)
    result = {
        "status": "HEALTHY", "report_age_minutes": age,
        "threshold_minutes": threshold_minutes,
        "last_report_utc": report["timestamp"],
        "ledger_events": report["verified_events"],
        "recovery_requested": False,
        "observation_gap_alert": False,
        "market_data_fresh": age <= threshold_minutes,
        "reason": "Current report is within the observation freshness target",
    }
    if age <= threshold_minutes:
        return result

    # Use only the workflow-specific run endpoint, not a page of unrelated CI.
    runs = []
    for item in workflow_runs:
        if not isinstance(item, dict) or not item.get("created_at"):
            raise ValueError("DATA_INVALID: malformed workflow-run metadata")
        if item.get("head_branch") != "main":
            continue
        runs.append(item)
    for item in runs:
        if item.get("status") in ("queued", "in_progress", "waiting",
                                  "pending", "requested"):
            # The workflow-run timestamp is NOT the runner start: a run can
            # wait for hours in a concurrency group before its job is assigned.
            # execute() enriches active runs from the Jobs API with the actual
            # job.started_at. Only a confirmed running job can be called STUCK.
            started = item.get("job_started_at") if item.get("status") == "in_progress" else None
            elapsed = minutes_since(started or item["created_at"], now)
            result["last_workflow_run"] = item.get("html_url")
            result["pending_age_minutes"] = elapsed
            if started:
                result["workflow_created_age_minutes"] = minutes_since(item["created_at"], now)
                result["workflow_elapsed_basis"] = "job_started_at"
            else:
                result["workflow_elapsed_basis"] = "created_at"
                result["queue_delay_alert"] = elapsed > PENDING_RUN_ALERT_MINUTES
                result.update(
                    status="IN_FLIGHT",
                    observation_gap_alert=True,
                    reason=("The lab workflow is queued or has no confirmed running "
                            "job; no duplicate writer is dispatched"))
                return result
            if elapsed > PENDING_RUN_ALERT_MINUTES:
                result.update(status="STUCK", reason="An executing lab job is stuck; refusing duplicate dispatch")
            else:
                # Detect absence of genuine market observations *even while*
                # a long-running paper job holds the canonical ledger lock.
                # No second writer is dispatched; surface this as an alert
                # rather than treating job liveness as quote-data freshness.
                result.update(
                    status="IN_FLIGHT",
                    observation_gap_alert=True,
                    reason=("An existing lab run is queued/executing, but "
                            "the authoritative market observation is stale; "
                            "no concurrent duplicate is dispatched"))
            return result
    if runs:
        latest = max(runs, key=lambda item: utc(item["created_at"]))
        elapsed = minutes_since(latest["created_at"], now)
        result["last_workflow_run"] = latest.get("html_url")
        result["last_workflow_run_age_minutes"] = elapsed
        if elapsed < cooldown_minutes:
            result.update(status="COOLDOWN", reason="Recent workflow run; avoid duplicate or retry storm")
            return result
    result.update(status="NEEDS_DISPATCH",
                  reason="Canonical report is stale and no active/recent lab run was found")
    return result


def handoff_decision(report, workflow_runs, now, completed_run_id):
    """One guarded next-run request after an observed successful lab completion.

    Only workflow_run completions for main may supply an ID. The GitHub
    workflow-specific API independently confirms the most recent successful
    lab job. A recent healthy coverage estimate can still precede a missed
    cron; complete runs therefore request one bounded successor if no other
    writer exists. No queued/running job, missing provenance, failed job or
    stale canonical report can trigger a handoff. A second authoritative
    read is required before requesting any dispatch.
    """
    if (not isinstance(completed_run_id,int) or
            isinstance(completed_run_id,bool) or completed_run_id<=0):
        return None
    if minutes_since(report["timestamp"],now)>14:
        return None
    metrics=report.get("scheduling_diagnostics") or {}
    ratio=metrics.get("estimated_10m_slot_coverage")
    n=metrics.get("recent_observed_intervals",0)
    # A once-healthy 72-gap window is NOT a guarantee that the next GitHub
    # scheduled job will launch on time. The old <95% requirement silently
    # disabled handoff at exactly the moment coverage recovered, allowing
    # further 60-120m holes despite still-open paper positions. Continue a
    # guarded, bounded successor while the lab is collecting genuine data.
    # One active/queued successor always suppresses dispatch; every new
    # handoff requires a freshly completed, verified successful main job.
    if (not isinstance(n,int) or isinstance(n,bool) or n<12 or
            isinstance(ratio,bool) or not isinstance(ratio,(int,float)) or
            not 0<=ratio<=1):
        return None
    mains=[r for r in workflow_runs if r.get("head_branch")=="main"]
    if not mains or any(r.get("status") in
                        ("queued","in_progress","waiting","pending","requested")
                        for r in mains):
        return None
    latest=max(mains,key=lambda r:utc(r["created_at"]))
    if (latest.get("id") != completed_run_id or
            latest.get("status")!="completed" or
            latest.get("conclusion")!="success" or
            not latest.get("updated_at") or
            not 0<=minutes_since(latest["updated_at"],now)<=15):
        return None
    return {"status":"NEEDS_HANDOFF","reason":(
        "A successful completed main lab run has no queued/running successor; "
        "always hand off a new bounded paper observer when real schedule history "
        "exists, even after recent coverage recovers. Single canonical writer, "
        "fresh quotes only, no historical backfills.") ,
        "handoff_source_run_id":completed_run_id,
        "handoff_coverage":ratio}


def evaluate_for_trigger(report, workflow_runs, now, threshold_minutes,
                         handoff_run_id=None):
    state=evaluate(report,workflow_runs,now,threshold_minutes=threshold_minutes)
    if state["status"]=="HEALTHY" and handoff_run_id is not None:
        active=[run for run in workflow_runs
                if run.get("head_branch")=="main" and
                run.get("status") in ("queued","in_progress","waiting",
                                      "pending","requested")]
        if active:
            # The report can be fresh while a successor has already queued.
            # Report this as IN_FLIGHT so the recheck is both safe and auditable.
            newest=max(active,key=lambda r:utc(r["created_at"]))
            started=newest.get("job_started_at")
            pending_age=minutes_since(started or newest["created_at"],now)
            state.update(status="IN_FLIGHT",
                         last_workflow_run=newest.get("html_url"),
                         pending_age_minutes=pending_age,
                         workflow_elapsed_basis=("job_started_at" if started else "created_at"),
                         reason="A successor lab run already exists; no handoff needed")
            if started:
                state["workflow_created_age_minutes"]=minutes_since(newest["created_at"],now)
            else:
                state["queue_delay_alert"]=pending_age>PENDING_RUN_ALERT_MINUTES
        else:
            candidate=handoff_decision(report,workflow_runs,now,handoff_run_id)
            if candidate:
                state.update(candidate)
    return state


class GithubAPI:
    def __init__(self, token):
        if not token:
            raise RuntimeError("AUTH_REQUIRED: guardian needs repository-scoped GITHUB_TOKEN")
        self.token = token

    def call(self, path, payload=None):
        if not path.startswith("/repos/") or "://" in path:
            raise ValueError("invalid GitHub API path")
        data = (json.dumps(payload, separators=(",", ":")).encode("utf-8")
                if payload is not None else None)
        request = urllib.request.Request(
            BASE + path, data=data,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": "Bearer " + self.token,
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "crypto-strategy-lab-schedule-guardian/1.0",
                **({"Content-Type": "application/json"} if data is not None else {}),
            }, method="POST" if data is not None else "GET")
        try:
            with urllib.request.urlopen(request, timeout=12) as response:
                raw = response.read()
                if payload is not None:
                    if response.status not in (200, 201, 202, 204):
                        raise RuntimeError("DISPATCH_FAILED: unexpected API response status")
                    return None
                return json.loads(raw)
        except urllib.error.HTTPError as exc:
            # Never print headers, request objects, tokens, or response bodies.
            raise RuntimeError("GITHUB_API_FAILURE: HTTP " + str(exc.code)) from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise RuntimeError("GITHUB_API_UNAVAILABLE: " + type(exc).__name__) from None


def annotate_active_job_runtime(repo, api, workflow_runs):
    """Attach actual runner start times for active main-branch jobs.

    Workflow-run timestamps can include long concurrency-queue delays. The
    Jobs API is authoritative for whether a runner has actually started.
    """
    prefix = "/repos/" + repo
    for item in workflow_runs:
        if (item.get("head_branch") != "main" or
                item.get("status") != "in_progress" or
                not isinstance(item.get("id"), int)):
            continue
        response = api.call(prefix + "/actions/runs/" +
                            str(item["id"]) + "/jobs?per_page=40")
        if not isinstance(response, dict) or not isinstance(response.get("jobs"), list):
            raise RuntimeError("DATA_UNAVAILABLE: unable to inspect active lab job")
        started = [job.get("started_at") for job in response["jobs"]
                   if isinstance(job, dict) and job.get("status") == "in_progress"
                   and job.get("started_at")]
        if started:
            item["job_started_at"] = min(started, key=utc)
    return workflow_runs


def execute(repo, api, now=None, allow_dispatch=False,
            threshold_minutes=MAX_REPORT_AGE_MINUTES,
            handoff_run_id=None):
    if not REPOSITORY_RE.fullmatch(repo):
        raise ValueError("invalid GITHUB_REPOSITORY")
    now = now or dt.datetime.now(UTC)
    prefix = "/repos/" + repo
    main = api.call(prefix + "/contents/data/report.json?ref=main")
    report = decode_report(main)
    runs_response = api.call(prefix + "/actions/workflows/" + WORKFLOW +
                             "/runs?per_page=40")
    if not isinstance(runs_response, dict) or not isinstance(runs_response.get("workflow_runs"), list):
        raise RuntimeError("DATA_UNAVAILABLE: unable to inspect lab workflow status")
    workflow_runs = annotate_active_job_runtime(repo, api, runs_response["workflow_runs"])
    state = evaluate_for_trigger(report, workflow_runs, now,
                                 threshold_minutes, handoff_run_id)
    if state["status"] == "STUCK":
        raise RuntimeError("STUCK_RUN: a workflow is still pending/running after " +
                           str(PENDING_RUN_ALERT_MINUTES) +
                           " minutes; manual investigation needed")
    if state["status"] in ("NEEDS_DISPATCH","NEEDS_HANDOFF") and allow_dispatch:
        pending_type=state["status"]
        # A primary paper run can finish between the first GET and this POST.
        # Re-read both sources immediately before writing; two staggered GitHub
        # guardians share a repository-wide concurrency group, but a scheduled
        # primary job is independent and may start at any moment.
        confirmation = decode_report(
            api.call(prefix + "/contents/data/report.json?ref=main"))
        current_runs = api.call(prefix + "/actions/workflows/" + WORKFLOW +
                                "/runs?per_page=40")
        if (not isinstance(current_runs, dict) or
                not isinstance(current_runs.get("workflow_runs"), list)):
            raise RuntimeError("DATA_UNAVAILABLE: cannot confirm workflow queue")
        fresh_runs = annotate_active_job_runtime(repo, api, current_runs["workflow_runs"])
        fresh_state = evaluate_for_trigger(
            confirmation,fresh_runs,now,threshold_minutes,handoff_run_id)
        if fresh_state["status"] == "STUCK":
            raise RuntimeError("STUCK_RUN: primary workflow has stalled")
        if fresh_state["status"] != pending_type:
            state = fresh_state
            state["recheck_prevented_duplicate"] = True
        else:
            api.call(prefix + "/actions/workflows/" + WORKFLOW +
                     "/dispatches", {"ref": "main"})
            handoff=pending_type=="NEEDS_HANDOFF"
            state.update(status=("HANDOFF_DISPATCHED" if handoff
                                 else "RECOVERY_DISPATCHED"),
                         recovery_requested=True,
                         handoff_requested=handoff,
                         recheck_prevented_duplicate=False,
                         reason="Authenticated workflow_dispatch accepted by GitHub API; "
                                "new paper observation NOT YET CONFIRMED")
    state["inspected_at_utc"] = now.astimezone(UTC).isoformat()
    state["guardian_source"] = "main report + GitHub workflow-specific runs API"
    state["real_exchange_orders"] = False
    return state


def main():
    parser = argparse.ArgumentParser(description="Paper lab schedule guardian")
    parser.add_argument("--recover", action="store_true",
                        help="Dispatch a missed lab workflow if safely necessary")
    parser.add_argument("--threshold-minutes", type=int,
                        default=MAX_REPORT_AGE_MINUTES)
    parser.add_argument("--handoff-run-id", type=int, default=None,
                        help="Only for successful main workflow_run completion; verified via API")
    parser.add_argument("--status-file", type=Path, default=None,
                        help="Write an atomic decision receipt for the following health check")
    args = parser.parse_args()
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    api = GithubAPI(os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN"))
    state = execute(repo, api, allow_dispatch=args.recover,
                    threshold_minutes=args.threshold_minutes,
                    handoff_run_id=args.handoff_run_id)
    print(json.dumps(state, indent=2, sort_keys=True))
    if state.get("observation_gap_alert"):
        print("::warning::PAPER_OBSERVATION_GAP: active/queued workflow "
              "does not establish a fresh quote; investigate real UTC "
              "gap, do not backfill missing observations")
    if args.status_file is not None:
        import tempfile
        fd, temporary = tempfile.mkstemp(prefix=".guardian-", dir=args.status_file.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(state, handle, sort_keys=True)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, args.status_file)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as out:
            out.write("### Schedule guardian\n\n")
            out.write("Status: **" + state["status"] + "**; canonical report age: " +
                      str(state["report_age_minutes"]) + " minutes.\n\n")
            out.write("The guardian dispatches a workflow, not a trade; successful "
                      "dispatch does not prove a fresh observed price.\n\n")
    if state["status"] in ("NEEDS_DISPATCH","NEEDS_HANDOFF"):
        raise SystemExit("SCHEDULE_STALE: recovery/handoff needed but not enabled")


if __name__ == "__main__":
    main()
