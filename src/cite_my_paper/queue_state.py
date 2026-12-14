"""Shared state for the daily queue, targeted retries and weekly reporting."""

import json
import re
from datetime import datetime
from zoneinfo import ZoneInfo

from .arxiv import matches_categories
from .core import utcnow
from .science import passes_screen


def ready_analysis(row):
    return bool(row.get("level") == "fulltext" and row.get("coverage", {}).get("complete", True))


def status(row):
    screen = json.loads(row["screened"] or "null") or {}
    if not screen or not screen.get("complete", True) or screen.get("paused_directions"):
        return "Pending"
    if not any(passes_screen(m) or m.get("uncertain") for m in screen.get("matches", [])):
        return "Screened out"
    return "Completed" if ready_analysis(json.loads(row["analysis"] or "null") or {}) else "Pending"


def version(row):
    return int((re.search(r"v(\d+)$", row["id"]) or [None, 0])[1])


def latest_rows(store, cfg):
    latest = {}
    for row in store.rows():
        paper = json.loads(row["data"])
        if matches_categories(paper, cfg.arxiv.categories):
            base = paper.get("base_id", paper["id"])
            if base not in latest or version(row) > version(latest[base]):
                latest[base] = row
    return list(latest.values())


def history(store, row):
    item = store.get("recovery:" + row["id"], {})
    return item if item.get("context") == row["context"] else {}


def record(store, row, problem, timezone, attempted, was_pending):
    previous = history(store, row)
    state = status(row)
    now = utcnow()
    day = datetime.fromisoformat(now).astimezone(ZoneInfo(timezone)).date().isoformat()
    item = dict(previous, context=row["context"], status=state)
    if attempted:
        item.update(last_attempt=now, attempts=item.get("attempts", 0) + 1)
    if state == "Pending":
        if problem:
            item.update(stage=problem["stage"], reason=problem["error"])
            # Only count paper-specific failures, never provider or connectivity errors.
            reason = problem["error"]
            if (
                problem["stage"] == "fulltext" and reason.startswith(("HTTP 404", "HTTP 410"))
            ) or reason.startswith(
                (
                    "PDF ",
                    "Expected the requested",
                    "Routing coverage",
                    "Screening coverage",
                    "Analysis coverage",
                    "CapsuleNotes coverage",
                    "Invalid routing",
                    "HTML does not contain",
                    "Invalid IPv6 URL",
                    "Card batches pending",
                    "Comparison batches pending",
                )
            ):
                if item.get("last_failure_day") != day:
                    item.update(last_failure_day=day, failure_days=item.get("failure_days", 0) + 1)
        if item.get("failure_days", 0) >= 3:
            item["status"] = "Failed"
    else:
        if was_pending or previous.get("status") in ("Pending", "Failed"):
            item["recovered_at"] = now
        item.update(failure_days=0, reason="", stage="")
        item.pop("last_failure_day", None)
    if previous or state == "Pending" or item.get("recovered_at"):
        store.set("recovery:" + row["id"], item)
    return item


def issue(row, item, current):
    paper = json.loads(row["data"])
    analysis = json.loads(row["analysis"] or "null") or {}
    return {
        "id": row["id"],
        "title": paper["title"],
        "url": paper["url"],
        "current": current,
        "status": item.get("status", "Pending"),
        "stage": item.get("stage", "Queue"),
        "reason": item.get("reason") or "Awaiting review",
        "attempts": item.get("attempts", 0),
        "source": analysis.get("source_format") or item.get("source", "unavailable"),
        "last_attempt": item.get("last_attempt"),
    }


def counts(issues):
    failed = sum(i["status"] == "Failed" for i in issues)
    pending = len(issues) - failed
    current = sum(i["current"] and i["status"] == "Pending" for i in issues)
    return dict(
        issues=issues,
        pending=pending,
        failed=failed,
        digest_pending=current,
        backlog_pending=pending - current,
        digest_failed=sum(i["current"] and i["status"] == "Failed" for i in issues),
    )
