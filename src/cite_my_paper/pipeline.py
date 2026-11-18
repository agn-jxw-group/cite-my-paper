from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from .arxiv import discover, fulltext, matches_categories, expand_categories
from .core import PROMPT_VERSION, Config, LLM, Network, Store, digest, jsonl, save, utcnow
from .reporting import report, send_mail, signature, direction_selections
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
    root: Path, cfg: Config, *, start=None, end=None, daily=False, topic=None, send=False, fresh=False
):
    store = Store(root)
    start, end = date_range(start, end, daily, store, cfg)
    folder = (
        root
        / "output/runs"
        / (datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ") + ("_daily" if daily else "_manual"))
    )
    folder.mkdir(parents=True)
    run = {
        "created": utcnow(),
        "start": str(start),
        "end": str(end),
        "date_basis": "UTC submission/update",
        "daily": daily,
        "fresh_analysis": fresh,
        "topic": topic,
        "config": cfg.model_dump(),
        "prompt_version": PROMPT_VERSION,
    }
    save(folder / "run.json", {**run, "status": "running"})
    errors = []
    net = Network(root, cfg.arxiv.delay_seconds)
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
    print(f"Discovering arXiv {start} through {end}", flush=True)
    try:
        found = discover(root, cfg, net, start, end)
        for p in found:
            store.upsert(p)
        if daily:
            scope = digest(expand_categories(cfg.arxiv.categories))
            store.set("discovered_until:" + scope, str(end))
            store.set("discovery_scope", scope)
            store.set("discovered_until", str(end))
    except Exception as exc:
        errors.append({"stage": "discovery", "error": safe_error(exc)})
        found = []
    jsonl(folder / "discovered.jsonl", found)
    selected_ids = {p["id"] for p in found}

    def unfinished(row):
        screened = json.loads(row["screened"]) if row["screened"] else None
        prior = json.loads(row["analysis"]) if row["analysis"] else None
        if not screened or not screened.get("complete", True) or screened.get("paused_directions"):
            return True
        if prior and prior.get("level") == "fulltext":
            return row["notified"] != signature(prior)
        return any(passes_screen(m) for m in screened["matches"])

    rows = [
        r
        for r in store.rows()
        if (r["id"] in selected_ids or (daily and unfinished(r)))
        and matches_categories(json.loads(r["data"]), cfg.arxiv.categories)
    ]
    if daily:
        latest = {}
        for row in rows:
            paper = json.loads(row["data"])
            base = paper.get("base_id", paper["id"])
            current = latest.get(base)
            if current is None or paper["updated"] > json.loads(current["data"])["updated"]:
                latest[base] = row
        rows = list(latest.values())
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
    ]
    with ThreadPoolExecutor(max_workers=cfg.llm.workers) as pool:
        futures = {
            pool.submit(work.screening, json.loads(r["data"]), cards, snapshots): r
            for r in pending_screen
            if snapshots
        }
        for future in as_completed(futures):
            row = futures[future]
            try:
                result = future.result()
                result["paused_directions"] = [d for d, s in statuses.items() if s["status"] == "paused"]
                store.update(row["id"], screened=result)
                row["screened"] = json.dumps(result)
                if not result["complete"]:
                    errors.append({"stage": "screen", "id": row["id"], "error": "Card batches pending retry"})
                print(f"Screened {row['id']}", flush=True)
            except Exception as exc:
                errors.append({"stage": "screen", "id": row["id"], "error": safe_error(exc)})
    screens = []
    candidates = []
    pending = sum(
        not r["screened"]
        or not json.loads(r["screened"])
        or not json.loads(r["screened"]).get("complete", True)
        for r in rows
    )
    for row in rows:
        screening = json.loads(row["screened"]) if row["screened"] else None
        if not screening:
            continue
        screens.append(screening)
        if any(passes_screen(m) or m.get("uncertain") for m in screening["matches"]):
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
                if cached and cached.get("level") == "fulltext"
                else abstract_analysis(paper, screening),
            }
            jobs.append(job)
            if cached and cached.get("level") == "fulltext":
                continue
            if attempted >= cfg.limits.max_fulltext_reviews_per_run:
                continue
            attempted += 1
            store.set("attempt:" + context + ":" + paper["id"], utcnow())
            print(f"Fetching HTML {paper['id']}: {paper['title']}", flush=True)
            try:
                # All arXiv calls stay on this one thread and shared rate limiter.
                full = fulltext(root, net, paper)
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
                            "error": "Comparison batches pending retry",
                        }
                    )
            except Exception as exc:
                errors.append({"stage": "analysis", "id": job["paper"]["id"], "error": safe_error(exc)})
            store.update(job["paper"]["id"], analysis=job["result"])
            job["row"]["analysis"] = json.dumps(job["result"])
    for job in jobs:
        result, row = job["result"], job["row"]
        if result["level"] != "fulltext":
            pending += 1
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
    selections = direction_selections(results, cfg)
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
    pending_ids = {
        r["id"]
        for r in rows
        if not r["screened"]
        or not json.loads(r["screened"])
        or not json.loads(r["screened"]).get("complete", True)
        or json.loads(r["screened"]).get("paused_directions")
    }
    pending_ids.update(j["paper"]["id"] for j in jobs if j["result"]["level"] != "fulltext")
    pending = len(pending_ids)
    jsonl(
        folder / "queue.jsonl",
        [
            {
                "id": r["id"],
                "pending": r["id"] in pending_ids,
                "context": r["context"],
                "screening": json.loads(r["screened"]) if r["screened"] else None,
            }
            for r in rows
        ],
    )
    run.update(
        status="completed_with_errors" if errors else "completed",
        discovered=len(found),
        queued=len(candidates),
        fulltext=sum(r["level"] == "fulltext" for r in results),
        pending=pending,
        errors=len(errors),
        model=llm.model,
        usage=llm.usage,
        usage_by_stage=usage_by_stage(llm.usage),
        direction_pending={d: sum(pending_for_direction(r, d) for r in rows) for d in snapshots},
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


def usage_by_stage(records):
    stages = {}
    for record in records:
        purpose = record["purpose"].lower()
        prefixes = (
            ("routing", ("route",)),
            ("screening", ("screen",)),
            ("extraction", ("read this scientific",)),
            ("comparison", ("compare the reusable", "resolve these comparison")),
            ("draft", ("write a concise collegial",)),
            (
                "library",
                (
                    "generate a short",
                    "group every",
                    "summarize this research",
                    "read the entire authored",
                    "extract",
                    "build a concise",
                ),
            ),
        )
        stage = next((name for name, starts in prefixes if purpose.startswith(starts)), "other")
        totals = stages.setdefault(
            stage, {"requests": 0, "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        )
        totals["requests"] += 1
        for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
            totals[key] += record.get("usage", {}).get(key, 0)
    return stages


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
