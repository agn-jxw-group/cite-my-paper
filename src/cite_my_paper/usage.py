"""Provider-reported response usage; cached calls and missing responses add no records."""

from datetime import datetime
from zoneinfo import ZoneInfo
import json


def summarize(records):
    records = list(records)
    result = {
        "responses": len(records),
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "reasoning_tokens": 0,
        "cached_prompt_tokens": 0,
    }
    for record in records:
        usage = record.get("usage", {})
        for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
            result[key] += usage.get(key, 0)
        result["reasoning_tokens"] += usage.get("completion_tokens_details", {}).get("reasoning_tokens", 0)
        result["cached_prompt_tokens"] += usage.get("prompt_tokens_details", {}).get("cached_tokens", 0)
    result["by_stage"] = usage_by_stage(records)
    result["note"] = (
        "Provider-reported responses, including repairs. Cache hits add no API usage. Timed-out requests may be unreported; this is not a balance or monetary charge."
    )
    return result


def read_usage(root, start=None, end=None, timezone="Asia/Shanghai"):
    path = root / "state/usage.jsonl"
    selected = []
    for line in path.read_text().splitlines() if path.exists() else []:
        try:
            record = json.loads(line)
        except ValueError:
            continue
        day = datetime.fromisoformat(record["at"]).astimezone(ZoneInfo(timezone)).date()
        if (start is None or day >= start) and (end is None or day <= end):
            selected.append(record)
    return {
        "timezone": timezone,
        "from": str(start) if start else None,
        "to": str(end) if end else None,
        **summarize(selected),
    }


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
