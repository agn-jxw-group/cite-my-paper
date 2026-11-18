"""Fresh English library analysis followed by a complete, explicitly dated arXiv run."""

import argparse
import json
import shutil
from datetime import date, datetime, timezone
from pathlib import Path

from cite_my_paper.core import LLM, Network, load_config, lock, save
from cite_my_paper.pipeline import execute

parser = argparse.ArgumentParser()
parser.add_argument("--model", required=True)
parser.add_argument("--from", dest="start", type=date.fromisoformat, required=True)
parser.add_argument("--to", dest="end", type=date.fromisoformat, required=True)
args = parser.parse_args()
root = Path(__file__).resolve().parents[1]
cfg = load_config(root)
cfg.llm.model = args.model
cfg.email.enabled = False
# The user requested the complete window: do not stop at the daily review allowance.
cfg.limits.max_fulltext_reviews_per_run = 10000
folder = root / "output/experiments" / datetime.now(timezone.utc).strftime("fresh-%Y%m%dT%H%M%SZ")
folder.mkdir(parents=True)
ledger = root / "state/usage.jsonl"
start_line = len(ledger.read_text().splitlines()) if ledger.exists() else 0
info = {
    "status": "running",
    "model": args.model,
    "thinking": cfg.llm.thinking,
    "start": str(args.start),
    "end": str(args.end),
    "language": "en",
    "fresh": True,
}
save(folder / "experiment.json", info)
try:
    with lock(root):
        if (root / "index/cards").exists():
            shutil.copytree(root / "index/cards", folder / "previous-cards")
        llm = LLM(cfg, root, Network(root), fresh=True)
        if args.model not in llm.models():
            raise RuntimeError("Requested model is not in the current available-model list")
        run = execute(root, cfg, start=args.start, end=args.end, fresh=True, send=False)
        shutil.copytree(root / "index/cards", folder / "cards")
        summary = json.loads((run / "run.json").read_text())
        info.update(status=summary["status"], run=str(run), report=str(run / "report.html"))
except Exception as exc:
    info.update(status="failed", error=type(exc).__name__)
    raise
finally:
    calls = (
        [json.loads(line) for line in ledger.read_text().splitlines()[start_line:]] if ledger.exists() else []
    )
    info["usage"] = {
        key: sum(c["usage"].get(key, 0) for c in calls)
        for key in ["prompt_tokens", "completion_tokens", "total_tokens"]
    }
    info["api_responses"] = len(calls)
    save(folder / "experiment.json", info)
    save(folder / "usage.json", calls)
    print("EXPERIMENT:", folder, flush=True)
