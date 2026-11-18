"""Render daily views of one completed window analysis, without new API calls."""

import argparse
import json
from datetime import date, timedelta
from pathlib import Path

from cite_my_paper.arxiv import in_dates
from cite_my_paper.core import Config, jsonl, save
from cite_my_paper.reporting import report
from cite_my_paper.science import passes_screen

parser = argparse.ArgumentParser()
parser.add_argument("--run", type=Path, required=True)
args = parser.parse_args()
source = args.run.resolve()
run = json.loads((source / "run.json").read_text())
if run["status"] == "running":
    raise RuntimeError("Window analysis has not finished")
cfg = Config.model_validate(run["config"])


def read_lines(name):
    return [json.loads(x) for x in (source / name).read_text().splitlines() if x.strip()]


papers = read_lines("discovered.jsonl")
screens = read_lines("screening.jsonl")
errors = read_lines("errors.jsonl")
analyses = [json.loads(p.read_text()) for p in (source / "analyses").glob("*.json")]
day = date.fromisoformat(run["start"])
while day <= date.fromisoformat(run["end"]):
    subset = [p for p in papers if in_dates(p, day, day, cfg.arxiv.include_revisions)]
    ids = {p["id"] for p in subset}
    rows = [r for r in analyses if r["paper"]["id"] in ids]
    selected = [s for s in screens if s["id"] in ids]
    relevant = [s for s in selected if any(passes_screen(m) for m in s["matches"])]
    day_errors = [
        e for e in errors if e.get("id") in ids or set(e.get("ids", [])) & ids or e["stage"] == "discovery"
    ]
    daily = {
        **run,
        "start": str(day),
        "end": str(day),
        "daily": False,
        "mode": "Daily view of a single fresh window analysis; shared papers may appear on more than one date.",
        "source_run": str(source),
        "discovered": len(subset),
        "queued": len(relevant),
        "fulltext": sum(r["level"] == "fulltext" for r in rows),
        "pending": len(subset) - len(selected) + sum(r["level"] != "fulltext" for r in rows),
        "errors": len(day_errors),
        "usage": [],
        "usage_note": "All API usage is attributed once to the parent experiment, not repeated for daily views.",
    }
    folder = source / "by-day" / str(day)
    folder.mkdir(parents=True, exist_ok=True)
    save(folder / "run.json", daily)
    jsonl(folder / "discovered.jsonl", subset)
    jsonl(folder / "screening.jsonl", selected)
    jsonl(folder / "errors.jsonl", day_errors)
    save(folder / "delivery.json", {"status": "not_requested"})
    report(folder, daily, rows, cfg)
    print(folder / "report.html")
    day += timedelta(days=1)
