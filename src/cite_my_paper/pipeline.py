from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from .arxiv import discover, fulltext, matches_categories, expand_categories, in_dates
from .core import PROMPT_VERSION, Config, LLM, Network, Store, digest, jsonl, save, utcnow
from .reporting import report, send_mail, signature, direction_selections, digest_rows
from .queue_state import counts, history, issue, latest_rows, record, ready_analysis, status as queue_status
from .usage import usage_by_stage
from .policy import contact_pair, main_pairs
from .science import draft_message, passes_screen
from .hierarchy import sync_library
from .workflow import Work, fair_order


def date_range(start, end, daily, store, cfg):
    if daily:
        end = datetime.now(timezone.utc).date() - timedelta(days=1)
        scope = digest(expand_categories(cfg.arxiv.categories))
        last = store.get("discovered_until:" + scope)
        if last is None and store.get("discovery_scope") in {None, scope}:
            # Old installations monitored all astro-ph; retain their watermark only for that scope.
            if store.get("discovery_scope") == scope or "astro-ph.*" in cfg.arxiv.categories:
                last = store.get("discovered_until")
        start = (
            date.fromisoformat(last) - timedelta(days=cfg.arxiv.overlap_days - 1)
            if last
            else end - timedelta(days=cfg.arxiv.initial_lookback_days - 1)
        )
        start = min(start, end)
    if start is None or end is None or start > end:
        raise ValueError("Specify one date or a valid inclusive date range")
    return start, end


def abstract_analysis(paper, screened):
    return {
        "paper": paper,
        "level": "abstract-only (full text unavailable or pending)",
        "summary": paper["abstract"],
        "contacts": [],
        "pairs": [
            {
                **m,
                "citation": {"status": "unknown", "evidence": "Full text unavailable"},
                "citation_scenario": m["reason"],
                "relationship": "potential",
                "evidence": [],
                "limitations": ["Abstract only: full text and citation status have not been verified."],
            }
            for m in screened["matches"]
            if passes_screen(m) or m.get("uncertain")
        ],
        "suggested_message": "",
        "directions": screened.get("routing", {}).get("directions", {}),
        "coverage": {
            "complete": False,
            "checked_ids": screened.get("checked_ids", []),
            "pending_batches": screened.get("pending_batches", []),
        },
    }


def execute(
    root: Path,
    cfg: Config,
    *,
    start=None,
    end=None,
    daily=False,
    topic=None,
    send=False,
    fresh=False,
    retry_papers=None,
):
    store = Store(root)
    if retry_papers is not None and (daily or send):
        raise ValueError("Recovery runs cannot send email or change daily discovery")
    start, end = date_range(start, end, daily, store, cfg)
    folder = (
        root
        / "output/runs"
        / (
            datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
            + ("_daily" if daily else "_retry" if retry_papers is not None else "_manual")
        )
    )
    folder.mkdir(parents=True)
    run = {
        "created": utcnow(),
        "start": str(end if daily else start),
        "end": str(end),
        "digest_date": str(end) if daily else None,
        "discovery_window": {"start": str(start), "end": str(end)},
        "date_basis": "UTC submission/update",
        "daily": daily,
        "fresh_analysis": fresh,
        "topic": topic,
        "config": cfg.model_dump(),
        "prompt_version": PROMPT_VERSION,
    }
    save(folder / "run.json", {**run, "status": "running"})
    errors = []
    net = Network(root, cfg.arxiv.delay_seconds, arxiv_use_proxy=cfg.arxiv.use_proxy)
    llm = LLM(cfg, root, net, fresh=fresh)
    cards, snapshots, statuses = sync_library(root, cfg, llm, topic)
    llm.resolve()
    from .references import read_references

    run["authored_references"] = read_references(root)
    run["directions"] = statuses
    run["direction_sources"] = {d: s["coverage"] for d, s in snapshots.items()}
    save(folder / "direction-snapshots.json", snapshots)
    save(folder / "authored-cards.json", cards)
    for d, status in statuses.items():
        if status["status"] == "paused":
            errors.append({"stage": "library", "direction": d, "error": status["error"]})
    work = Work(root, llm)
    context = digest(
        [
            {d: s["version"] for d, s in snapshots.items()},
            llm.model,
            cfg.llm.thinking,
            cfg.retrieval.model_dump(),
            PROMPT_VERSION,
        ]
    )
    if retry_papers is None:
        print(f"Discovering arXiv {start} through {end}", flush=True)
    try:
        from .discovery_retry import discover_with_retry

        found = (
            retry_papers
            if retry_papers is not None
            else discover_with_retry(root, cfg, net, start, end, discover_fn=discover)
        )
        run["discovery_status"] = "saved" if retry_papers is not None else "completed"
        run["digest_discovered"] = (
            sum(in_dates(p, end, end, cfg.arxiv.include_revisions) for p in found) if daily else len(found)
        )
        for p in found:
            store.upsert(p)
        if daily:
            scope = digest(expand_categories(cfg.arxiv.categories))
            store.set("discovered_until:" + scope, str(end))
            store.set("discovery_scope", scope)
            store.set("discovered_until", str(end))
    except Exception as exc:
        run["discovery_status"] = "failed"
        run["digest_discovered"] = None
        run["discovery_error"] = safe_error(exc)
        errors.append({"stage": "discovery", "error": safe_error(exc)})
        found = []
    jsonl(folder / "discovered.jsonl", found)
    selected_ids = {p["id"] for p in found}

    rows, held, recovering = [], [], set()
    for row in latest_rows(store, cfg) if daily else store.rows():
        if not matches_categories(json.loads(row["data"]), cfg.arxiv.categories):
            continue
        pending = queue_status(row) == "Pending"
        if (
            daily
            and pending
            and row["context"] == context
            and history(store, row).get("status") == "Failed"
            and not fresh
        ):
            held.append(row)
            continue
        if row["id"] not in selected_ids:
            if not daily:
                continue
            if not pending:
                prior = json.loads(row["analysis"] or "null")
                if not cfg.email.enabled or not prior or row["notified"] == signature(prior):
                    continue
        if pending and (retry_papers is not None or row["context"]):
            recovering.add(row["id"])
        rows.append(row)
    attempted_ids = set()
    for row in rows:
        prior = json.loads(row["analysis"]) if row["analysis"] else None
        historical_complete = (
            daily
            and row["id"] not in selected_ids
            and prior
            and prior.get("level") == "fulltext"
            and not (json.loads(row["screened"]) if row["screened"] else {}).get("paused_directions")
        )
        if fresh or (row["context"] != context and not historical_complete):
            store.update(row["id"], screened=None, analysis=None, context=context)
            row.update(screened=None, analysis=None, context=context)
    pending_screen = [
        r
        for r in rows
        if not r["screened"]
        or not json.loads(r["screened"])
        or not json.loads(r["screened"]).get("complete", True)
        or json.loads(r["screened"]).get("paused_directions")
    ]
    with ThreadPoolExecutor(max_workers=cfg.llm.workers) as pool:
        futures = {
            pool.submit(work.screening, json.loads(r["data"]), cards, snapshots): r
            for r in pending_screen
            if snapshots
        }
        for future in as_completed(futures):
            row = futures[future]
            attempted_ids.add(row["id"])
            try:
                result = future.result()
                result["paused_directions"] = [d for d, s in statuses.items() if s["status"] == "paused"]
                if row["id"] in recovering:
                    row["analysis"] = None
                    store.update(row["id"], analysis=None)
                store.update(row["id"], screened=result)
                row["screened"] = json.dumps(result)
                if not result["complete"]:
                    errors.append(
                        {
                            "stage": "screen",
                            "id": row["id"],
                            "error": result.get("failure_reason") or "Card batches pending retry",
                        }
                    )
                print(f"Screened {row['id']}", flush=True)
            except Exception as exc:
                errors.append({"stage": "screen", "id": row["id"], "error": safe_error(exc)})
    screens = []
    candidates = []
    for row in rows:
        screening = json.loads(row["screened"]) if row["screened"] else None
        if not screening:
            continue
        screens.append(screening)
        if screening.get("complete", True) and any(
            passes_screen(m) or m.get("uncertain") for m in screening["matches"]
        ):
            candidates.append((row, screening))
    candidates.sort(
        key=lambda x: max(((m["relevance"], m["contact_value"]) for m in x[1]["matches"]), default=(0, 0)),
        reverse=True,
    )
    # Stable secondary priority: unattempted papers first, then oldest retry.
    # Missing HTML must not consume every day's entire review allowance forever.
    candidates.sort(key=lambda x: store.get("attempt:" + context + ":" + x[0]["id"], ""))
    order = sorted(snapshots)
    cursor = store.get("direction_queue_cursor", 0) % max(1, len(order))
    order = order[cursor:] + order[:cursor]
    candidates = fair_order(candidates, order)
    if retry_papers is None:
        store.set("direction_queue_cursor", cursor + 1)
    jsonl(folder / "screening.jsonl", screens)
    jsonl(folder / "retrieval.jsonl", [s.get("routing", {}) for s in screens])
    results = []
    attempted = 0
    jobs = []

    with ThreadPoolExecutor(max_workers=cfg.llm.workers) as pool:
        futures = {}
        for row, screening in candidates:
            paper = json.loads(row["data"])
            cached = json.loads(row["analysis"]) if row["analysis"] else None
            job = {
                "row": row,
                "paper": paper,
                "result": cached
                if cached and ready_analysis(cached)
                else abstract_analysis(paper, screening),
            }
            jobs.append(job)
            if cached and ready_analysis(cached):
                continue
            if attempted >= cfg.limits.max_fulltext_reviews_per_run:
                continue
            attempted += 1
            attempted_ids.add(paper["id"])
            store.set("attempt:" + context + ":" + paper["id"], utcnow())
            print(f"Reading full text {paper['id']}: {paper['title']}", flush=True)
            try:
                # All arXiv calls stay on this one thread and shared rate limiter.
                full = fulltext(root, net, paper)
                job["result"]["source_format"] = full.get("source_format", "html")
                futures[pool.submit(work.review, paper, full, cards, screening)] = job
            except Exception as exc:
                errors.append({"stage": "fulltext", "id": paper["id"], "error": safe_error(exc)})
        for future in as_completed(futures):
            job = futures[future]
            try:
                job["result"] = future.result()
                if job["result"]["level"] != "fulltext":
                    errors.append(
                        {
                            "stage": "analysis",
                            "id": job["paper"]["id"],
                            "error": job["result"]["coverage"].get("failure_reason")
                            or "Comparison batches pending retry",
                        }
                    )
            except Exception as exc:
                errors.append({"stage": "analysis", "id": job["paper"]["id"], "error": safe_error(exc)})
            store.update(job["paper"]["id"], analysis=job["result"])
            job["row"]["analysis"] = json.dumps(job["result"])
    for job in jobs:
        result, row = job["result"], job["row"]
        if not (daily and row["notified"] == signature(result)):
            results.append(result)
    candidate_ids = {row["id"] for row, _ in candidates}
    for row in rows:
        if row["id"] in candidate_ids:
            continue
        screening = json.loads(row["screened"]) if row["screened"] else None
        screening = screening or {"matches": [], "complete": False}
        result = abstract_analysis(json.loads(row["data"]), screening)
        if screening.get("complete"):
            result["level"] = "excluded after abstract screening"
            result["coverage"]["complete"] = True
        else:
            result["level"] = "screening pending"
        results.append(result)
    selections = direction_selections(digest_rows(results, run), cfg)
    draft_rows = {}
    for direction, selected in selections.items():
        for row in selected:
            useful = [p for p in main_pairs(row, direction, cfg) if contact_pair(p, cfg)]
            if useful:
                entry = draft_rows.setdefault(row["paper"]["id"], {"row": row, "pairs": {}})
                entry["pairs"].update({p["paper_id"]: p for p in useful})
    with ThreadPoolExecutor(max_workers=cfg.llm.workers) as pool:
        futures = {
            pool.submit(
                draft_message, llm, {**entry["row"], "pairs": list(entry["pairs"].values())}, cards
            ): entry["row"]
            for entry in draft_rows.values()
            if not entry["row"].get("suggested_message")
        }
        for future in as_completed(futures):
            row = futures[future]
            try:
                row["suggested_message"] = future.result()
            except Exception as exc:
                errors.append({"stage": "draft", "id": row["paper"]["id"], "error": safe_error(exc)})
    for job in jobs:
        store.update(job["paper"]["id"], analysis=job["result"])
        job["row"]["analysis"] = json.dumps(job["result"])
    problems = {e["id"]: e for e in errors if e["stage"] in ("analysis", "fulltext", "screen")}
    queue, issues, recovered = [], [], []
    for row in rows + held:
        ident = row["id"]
        item = record(
            store,
            row,
            problems.get(ident),
            cfg.schedule.timezone,
            ident in attempted_ids,
            ident in recovering,
        )
        if item["status"] in ("Pending", "Failed"):
            current = not daily or in_dates(json.loads(row["data"]), end, end, cfg.arxiv.include_revisions)
            issues.append(issue(row, item, current))
        elif ident in recovering:
            recovered.append(ident)
        queue.append(
            {
                "id": ident,
                "pending": item["status"] in ("Pending", "Failed"),
                "status": item["status"],
                "context": row["context"],
                "screening": json.loads(row["screened"] or "null"),
            }
        )
    if daily or retry_papers is not None:
        completed = {
            json.loads(r["data"]).get("base_id", r["id"]): r["id"]
            for r in rows
            if queue_status(r) != "Pending"
        }
        for old in store.rows():
            base_id = json.loads(old["data"]).get("base_id")
            if base_id in completed and old["id"] != completed[base_id] and queue_status(old) == "Pending":
                queue.append(
                    {
                        "id": old["id"],
                        "status": "Superseded",
                        "replaced_by": completed[base_id],
                        "pending": False,
                        "context": old["context"],
                        "screening": None,
                    }
                )
    jsonl(folder / "queue.jsonl", queue)
    run.update(
        status="completed_with_errors"
        if errors or any(i["status"] == "Failed" for i in issues)
        else "completed",
        discovered=len(found),
        queued=len(candidates),
        fulltext=sum(r["level"] == "fulltext" for r in results),
        **counts(issues),
        recovered=len(recovered),
        recovered_ids=recovered,
        errors=len(errors),
        model=llm.model,
        usage=llm.usage,
        usage_by_stage=usage_by_stage(llm.usage),
        direction_pending={d: sum(pending_for_direction(r, d) for r in rows + held) for d in snapshots},
    )
    run["direction_pending"].update({d: len(rows) for d, s in statuses.items() if s["status"] == "paused"})
    save(folder / "run.json", run)
    jsonl(folder / "work.jsonl", work.events)
    jsonl(folder / "errors.jsonl", errors)
    results = report(folder, run, results, cfg)
    save(folder / "delivery.json", {"status": "not_requested"})
    if send or (daily and cfg.email.enabled):
        try:
            send_mail(cfg, store, folder)
            if daily:
                for result in results:
                    store.update(result["paper"]["id"], notified=signature(result))
        except Exception as exc:
            errors.append({"stage": "email", "error": safe_error(exc)})
            if json.loads((folder / "delivery.json").read_text())["status"] == "not_requested":
                save(folder / "delivery.json", {"status": "configuration_missing_or_invalid"})
            jsonl(folder / "errors.jsonl", errors)
            run["errors"] = len(errors)
            run["status"] = "completed_with_errors"
            save(folder / "run.json", run)
            report(folder, run, results, cfg)
    print(f"Report: {folder / 'report.html'}", flush=True)
    return folder


def safe_error(exc):
    # Never serialize request bodies, headers, environment values, or SMTP responses.
    import httpx

    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code} from {exc.request.url.host}"
    if isinstance(exc, (RuntimeError, ValueError)):
        return str(exc)[:300]
    return type(exc).__name__


def pending_for_direction(row, direction):
    screen = (json.loads(row["screened"]) if row["screened"] else None) or {}
    if not screen or not screen.get("complete", True):
        return True
    ids = set(screen.get("routing", {}).get("directions", {}).get(direction, []))
    if not any(
        m["paper_id"] in ids and (passes_screen(m) or m.get("uncertain")) for m in screen.get("matches", [])
    ):
        return False
    analysis = (json.loads(row["analysis"]) if row["analysis"] else None) or {}
    coverage = analysis.get("coverage", {}).get("per_direction", {}).get(direction)
    return not (
        coverage.get("complete", False) if coverage is not None else analysis.get("level") == "fulltext"
    )
