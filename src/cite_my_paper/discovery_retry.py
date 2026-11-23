"""Bounded discovery recovery, preserving the original date window."""

import json
import time

from .arxiv import discover


def discover_with_retry(root, cfg, net, start, end, discover_fn=discover):
    for attempt in range(cfg.arxiv.discovery_attempts):
        try:
            return discover_fn(root, cfg, net, start, end)
        except Exception as exc:
            import httpx

            transient = isinstance(exc, (httpx.TransportError, httpx.HTTPStatusError))
            transient = transient or (
                isinstance(exc, RuntimeError)
                and any(
                    word in str(exc) for word in ("429", "cooldown", "Rate limited", "Network unavailable")
                )
            )
            if not transient or attempt + 1 == cfg.arxiv.discovery_attempts:
                raise
            wait = cfg.arxiv.retry_delay_seconds
            marker = root / "state/arxiv-cooldown.json"
            if marker.exists():
                wait = max(wait, json.loads(marker.read_text())["until"] - time.time() + 1)
            print(
                f"arXiv discovery deferred: retry {attempt + 2}/{cfg.arxiv.discovery_attempts} in {int(wait)}s",
                flush=True,
            )
            time.sleep(wait)
