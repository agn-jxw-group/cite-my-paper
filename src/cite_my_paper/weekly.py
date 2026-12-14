"""Build a weekly digest from locally persisted daily analysis."""

from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
import json
import time

from .arxiv import in_dates, matches_categories
from .core import Store, digest, lock, save, utcnow
from .group_library import GROUP_STATE, topic_slug
from .pipeline import abstract_analysis
from .reporting import mail_settings, report, send_mail
from .queue_state import counts, history, issue, status, version, ready_analysis


def week_bounds(start=None, today=None):
    today = today or datetime.now(timezone.utc).date()
    monday = today - timedelta(days=today.weekday())
    start = start or monday - timedelta(days=7)
    if start.weekday() != 0 or start >= monday:
        raise ValueError("Choose the Monday of a completed UTC week")
    return start, start + timedelta(days=6)


def acquire_weekly_lock(root, wait_seconds):
    """Retry lock acquisition only, never retry a report or SMTP operation."""
    from contextlib import ExitStack

    stack = ExitStack()
    deadline = time.monotonic() + wait_seconds
    while True:
        try:
            stack.enter_context(lock(root))
            return stack
        except RuntimeError as exc:
            if str(exc) != "Another cite-my-paper operation is running" or time.monotonic() >= deadline:
                raise
            time.sleep(min(30, max(0, deadline - time.monotonic())))


def weekly_runs(root, cfg, start, end):
    days = {start + timedelta(days=i) for i in range(7)}
    covered, usage, pending_before, catchup = set(), [], set(), set()
    categories = set(cfg.arxiv.categories)
    runs = root / "output/runs"
    for path in sorted([*runs.glob("*_daily/run.json"), *runs.glob("*_retry/run.json")]):
        run = json.loads(path.read_text())
        if run.get("status") not in {"completed", "completed_with_errors"}:
            continue
        if set(run.get("config", {}).get("arxiv", {}).get("categories", [])) != categories:
            continue
        if run["config"]["arxiv"]["include_revisions"] != cfg.arxiv.include_revisions or run.get("topic"):
            continue
        # Retry outcomes close historic queue entries but grant no discovery coverage
        # and are billed separately from scheduled daily analysis.
        retry = path.parent.name.endswith("_retry")
        target = date.fromisoformat(run["created"][:10] if retry else run["digest_date"])
        if not retry and run.get("discovery_status") == "completed" and target >= start:
            window = run["discovery_window"]
            left, right = date.fromisoformat(window["start"]), date.fromisoformat(window["end"])
            covered.update(d for d in days if left <= d <= right)
        if target > end:
            continue
        queue = path.with_name("queue.jsonl")
        if queue.exists():
            for line in queue.read_text().splitlines():
                item = json.loads(line)
                if item.get("status") == "Superseded":
                    pending_before.discard(item["id"])
                    catchup.discard(item["id"])
                elif item["pending"]:
                    pending_before.add(item["id"])
                elif target in days and item["id"] in pending_before:
                    catchup.add(item["id"])
                    pending_before.discard(item["id"])
                else:
                    pending_before.discard(item["id"])
        if target in days and not retry:
            usage.extend(run.get("usage", []))
    return sorted(str(d) for d in days - covered), usage, catchup, pending_before


def prepare_rows(store, cfg, start, end, catchup, pending_before, audit=None):
    if audit is None:
        audit = {}
    issues, recovered, superseded = [], [], []
    versions = defaultdict(list)
    for row in store.rows():
        paper = json.loads(row["data"])
        if paper["updated"][:10] <= str(end) and matches_categories(paper, cfg.arxiv.categories):
            versions[paper["base_id"]].append(row)
    current, earlier = [], []
    in_week = pending = backlog = 0
    for group in versions.values():
        group.sort(key=version, reverse=True)
        scoped = [
            row for row in group if in_dates(json.loads(row["data"]), start, end, cfg.arxiv.include_revisions)
        ]
        tracked = [r for r in group if r["id"] in catchup | pending_before]
        if scoped:
            in_week += 1
        elif not tracked:
            continue
        latest = group[0]
        if status(latest) != "Pending":
            superseded.extend(r["id"] for r in tracked if r != latest and r["id"] in pending_before)
            if not scoped and latest not in tracked:
                continue
        options = scoped or group
        latest = options[0]
        screen = json.loads(latest["screened"] or "null") or {}
        analysis = json.loads(latest["analysis"] or "null") or {}
        complete = bool(screen and screen.get("complete", True) and not screen.get("paused_directions"))
        incomplete = status(latest) == "Pending"
        item = history(store, latest)
        if incomplete:
            issues.append(issue(latest, item, bool(scoped)))
        elif latest["id"] in catchup | pending_before or item.get("recovered_at"):
            recovered.append(latest["id"])
        if scoped:
            pending += incomplete
        else:
            backlog += incomplete
        reviewed = analysis if ready_analysis(analysis) else None
        if incomplete and not reviewed:
            reviewed = next(
                (a for r in options[1:] if ready_analysis(a := json.loads(r["analysis"] or "null") or {})),
                None,
            )
        if reviewed:
            (current if scoped else earlier).append(reviewed)
        elif incomplete:
            record = analysis or abstract_analysis(json.loads(latest["data"]), {"matches": [], **screen})
            if not complete and not analysis:
                record["level"] = "screening pending"
            (current if scoped else earlier).append(record)
    audit.update(
        **counts(issues), recovered=len(recovered), recovered_ids=recovered, superseded_ids=superseded
    )
    return current + earlier, in_week, pending, backlog


def build_weekly(root, cfg, start, end, send=False):
    store = Store(root)
    recipients = sorted(set(mail_settings(cfg)[2])) if send else []
    folder = root / "output/weekly" / str(start) / ("preview" if not send else digest(recipients)[:16])
    folder.mkdir(parents=True, exist_ok=True)
    if send:
        cfg = cfg.model_copy(
            update={"email": cfg.email.model_copy(update={"allowed_recipients": recipients})}
        )
        key = digest([str(folder.resolve()), recipients, False])
        prior = store.db.execute("SELECT status FROM deliveries WHERE id=?", (key,)).fetchone()
        if prior and prior[0] in {"sent", "sending", "unknown"}:
            print(f"Weekly delivery already recorded ({prior[0]}): {folder}")
            return folder

    missing, usage, catchup, pending_before = weekly_runs(root, cfg, start, end)
    audit = {}
    rows, count, pending, backlog = prepare_rows(store, cfg, start, end, catchup, pending_before, audit)
    directions = {}
    for path in (root / "index/directions").glob("*/status.json"):
        status = json.loads(path.read_text())
        directions[status["direction"]] = status
    approved = root / GROUP_STATE / "topics.approved.json"
    topic_labels = {}
    if approved.exists():
        proposal = json.loads(approved.read_text())
        if proposal.get("approved") is True:
            topic_labels = {topic_slug(t["name"]): t["name"] for t in proposal["topics"]}
    references = root / "index/references.json"
    from .references import read_references

    run = dict(
        status="completed_with_errors" if missing or pending or backlog else "completed",
        created=utcnow(),
        start=str(start),
        end=str(end),
        daily=False,
        weekly=True,
        missing_dates=missing,
        discovery_status="partial" if missing else "completed",
        mode="Weekly digest · tokens reported by daily runs for this week",
        config=cfg.model_dump(),
        discovered=count,
        queued=len(rows),
        **audit,
        fulltext=sum(ready_analysis(row) for row in rows),
        errors=len(missing) + pending + backlog,
        directions=directions,
        topic_labels=topic_labels,
        direction_pending={},
        authored_references=read_references(root) if references.exists() else {},
        usage=usage,
    )
    save(folder / "run.json", run)
    report(folder, run, rows, cfg)
    preserve = folder / "delivery.json"
    if not preserve.exists():
        save(preserve, {"status": "not_requested"})
    if send:
        send_mail(cfg, store, folder)
    return folder
