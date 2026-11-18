"""Small, explicitly labeled real-API regression. Never discovers a date window or sends mail."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
from pathlib import Path

from cite_my_paper.arxiv import fulltext
from cite_my_paper.core import LLM, Network, jsonl, load_config, lock, save, utcnow
from cite_my_paper.hierarchy import sync_library
from cite_my_paper.pipeline import abstract_analysis, usage_by_stage
from cite_my_paper.reporting import report
from cite_my_paper.science import draft_message, passes_screen
from cite_my_paper.workflow import Work

root = Path(__file__).resolve().parents[1]
cfg = load_config(root)
cfg.email.enabled = False
folder = root / "output/validation" / datetime.now(timezone.utc).strftime("hierarchy-%Y%m%dT%H%M%SZ")
folder.mkdir(parents=True)
ids = {"2611.12595v2", "2509.05724v4", "2611.17207v1"}
source = root / "output/runs/20261116T121955043602Z_manual/discovered.jsonl"
papers = [p for line in source.read_text().splitlines() if (p := json.loads(line))["id"] in ids]
if len(papers) != len(ids):
    raise RuntimeError("Missing local regression metadata; no substitute papers selected")
run = dict(
    created=utcnow(),
    start="2026-11-10",
    end="2026-11-12",
    mode="Small API regression: 3 hand-selected cached abstracts, 1 positive full-text review. Not a complete date digest.",
    discovered=len(papers),
    queued=0,
    fulltext=0,
    pending=0,
    errors=0,
    model=cfg.llm.model,
    thinking=cfg.llm.thinking,
)
with lock(root):
    net = Network(root, cfg.arxiv.delay_seconds)
    llm = LLM(cfg, root, net)
    cards, snapshots, statuses = sync_library(root, cfg, llm)
    if any(s["status"] == "paused" for s in statuses.values()):
        raise RuntimeError("Direction synchronization failed; inspect index/directions/*/status.json")
    run["directions"] = statuses
    run["direction_pending"] = {d: 0 for d in snapshots}
    save(folder / "direction-snapshots.json", snapshots)
    save(folder / "authored-cards.json", cards)
    work = Work(root, llm)
    rows, checks = [], []
    with ThreadPoolExecutor(max_workers=cfg.llm.workers) as pool:
        screens = list(pool.map(lambda p: work.screening(p, cards, snapshots), papers))
    for p, screened in zip(papers, screens, strict=True):
        matched = any(passes_screen(m) for m in screened["matches"])
        checks.append(
            {
                "id": p["id"],
                "complete": screened["complete"],
                "passed": matched,
                "expected_pass": p["id"] == "2611.12595v2",
            }
        )
        result = abstract_analysis(p, screened)
        if matched and p["id"] == "2611.12595v2":
            full = fulltext(root, net, p)
            result = work.review(p, full, cards, screened)
            run["queued"] += 1
            run["fulltext"] += result["level"] == "fulltext"
            if result["level"] == "fulltext" and any(m["contact_value"] > 0 for m in result["pairs"]):
                result["suggested_message"] = draft_message(llm, result, cards)
        elif screened["complete"] and not matched:
            result["level"] = "excluded after abstract screening"
            result["coverage"]["complete"] = True
        rows.append(result)
    run["checks"] = checks
    run["regression_passed"] = (
        all(c["complete"] and c["passed"] == c["expected_pass"] for c in checks) and run["fulltext"] == 1
    )
    run["usage"] = llm.usage
    run["usage_by_stage"] = usage_by_stage(llm.usage)
    save(folder / "run.json", run)
    jsonl(folder / "screening.jsonl", screens)
    jsonl(folder / "work.jsonl", work.events)
    save(folder / "delivery.json", {"status": "not_requested"})
    report(folder, run, rows, cfg)
    print(
        json.dumps(
            {
                "report": str(folder / "report.html"),
                "passed": run["regression_passed"],
                "usage": run["usage_by_stage"],
            },
            indent=2,
        )
    )
