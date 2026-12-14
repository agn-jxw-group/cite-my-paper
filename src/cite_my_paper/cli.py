from __future__ import annotations

import json
import os
from datetime import date
from pathlib import Path
from typing import Annotated

import typer

from .core import LLM, Network, Store, load_config, lock
from .pipeline import execute
from .reporting import mail_settings, send_mail
from .hierarchy import sync_library

app = typer.Typer(no_args_is_help=True, pretty_exceptions_enable=False)
library = typer.Typer(no_args_is_help=True)
mail = typer.Typer(no_args_is_help=True)
digest_cli = typer.Typer(no_args_is_help=True)
group = typer.Typer(no_args_is_help=True)
app.add_typer(digest_cli, name="digest")
library.add_typer(group, name="group")
app.add_typer(library, name="library")
app.add_typer(mail, name="mail")


def setup(root):
    root = root.expanduser().resolve()
    cfg = load_config(root)
    from .arxiv import expand_categories

    cfg.arxiv.categories = expand_categories(cfg.arxiv.categories)
    return root, cfg


@library.command("ingest")
def ingest(
    pdf: Path,
    direction: Annotated[
        str, typer.Option("--library", "--topic", help="Target research direction, e.g. LRD.")
    ],
    name: str | None = None,
    metadata: Path | None = None,
    api_url: str | None = None,
    build: bool = False,
    root: Path = Path("."),
):
    """Convert an authored PDF with local/cloud MinerU and archive it in a library direction."""
    from .ingest import import_pdf

    root, cfg = setup(root)
    with lock(root):
        target = import_pdf(root, cfg, pdf, direction, name=name, metadata=metadata, api_url=api_url)
        typer.echo("Imported paper: " + str(target))
        if build:
            _, _, statuses = sync_library(
                root, cfg, LLM(cfg, root, Network(root, arxiv_use_proxy=cfg.arxiv.use_proxy))
            )
            if any(s["status"] == "paused" for s in statuses.values()):
                typer.echo("Paper imported; contribution-card build needs retry with library build.")
                raise typer.Exit(1)
        else:
            typer.echo("Run library build, or let the next analysis update contribution cards.")


@library.command("build")
def build(root: Path = Path("."), topic: str | None = None, fresh: bool = False):
    """Build/update contribution cards from local Markdown papers."""
    root, cfg = setup(root)
    with lock(root):
        cards, snapshots, statuses = sync_library(
            root, cfg, LLM(cfg, root, Network(root, arxiv_use_proxy=cfg.arxiv.use_proxy), fresh=fresh), topic
        )
    typer.echo(f"Synced {len(cards)} cards and {len(snapshots)} directions")
    typer.echo(json.dumps(statuses, indent=2))
    if any(s["status"] == "paused" for s in statuses.values()):
        raise typer.Exit(1)


@library.command("translate")
def translate(root: Path = Path(".")):
    """Translate existing contribution cards to English via API, retaining originals in an archive."""
    from .science import translate_cards

    root, cfg = setup(root)
    with lock(root):
        records = translate_cards(
            root, cfg, LLM(cfg, root, Network(root, arxiv_use_proxy=cfg.arxiv.use_proxy))
        )
    typer.echo(f"Translated {len(records)} contribution cards to English")


@app.command()
def run(
    date_: Annotated[str | None, typer.Option("--date")] = None,
    from_: Annotated[str | None, typer.Option("--from")] = None,
    to: Annotated[str | None, typer.Option("--to")] = None,
    daily: bool = False,
    topic: str | None = None,
    send_email: bool = False,
    fresh: bool = False,
    categories: Annotated[list[str] | None, typer.Option("--category")] = None,
    root: Path = Path("."),
):
    """Analyze an inclusive UTC date range, or resume the daily queue."""
    modes = int(date_ is not None) + int(from_ is not None or to is not None) + int(daily)
    if modes != 1 or (bool(from_) != bool(to)):
        raise typer.BadParameter("Choose --date, --from AND --to, or --daily")
    try:
        start = date.fromisoformat(date_ or from_) if date_ or from_ else None
        end = date.fromisoformat(date_ or to) if date_ or to else None
    except ValueError:
        raise typer.BadParameter("Dates must be YYYY-MM-DD") from None
    if start and end and start > end:
        raise typer.BadParameter("--from must not exceed --to")
    root, cfg = setup(root)
    if categories:
        from .arxiv import expand_categories

        cfg.arxiv.categories = expand_categories(categories)
    with lock(root):
        execute(root, cfg, start=start, end=end, daily=daily, topic=topic, send=send_email, fresh=fresh)


@digest_cli.command("retry")
def retry(
    ids: Annotated[list[str] | None, typer.Option("--id")] = None,
    from_: Annotated[str | None, typer.Option("--from")] = None,
    to: Annotated[str | None, typer.Option("--to")] = None,
    failed: bool = False,
    root: Path = Path("."),
):
    """Resume pending saved papers without email. Use --failed for failed papers only."""
    from .queue_state import history, latest_rows, status
    from .arxiv import in_dates

    root, cfg = setup(root)
    start = date.fromisoformat(from_) if from_ else date.min
    end = date.fromisoformat(to) if to else date.max
    if start > end:
        raise typer.BadParameter("--from must not exceed --to")
    with lock(root):
        store = Store(root)
        selected = []
        for row in latest_rows(store, cfg):
            paper = json.loads(row["data"])
            if ids and row["id"] not in ids and paper["base_id"] not in ids:
                continue
            if status(row) != "Pending" or not in_dates(paper, start, end, cfg.arxiv.include_revisions):
                continue
            is_failed = history(store, row).get("status") == "Failed"
            if (failed and not is_failed) or (is_failed and not (failed or ids)):
                continue
            selected.append(paper)
        if not selected:
            typer.echo("No matching unresolved papers.")
            return
        days = [date.fromisoformat(p["updated"][:10]) for p in selected]
        typer.echo(f"Retrying {len(selected)} saved papers")
        execute(root, cfg, start=min(days), end=max(days), retry_papers=selected)


@digest_cli.command("weekly")
def weekly(
    week_start: str | None = None,
    send_email: bool = False,
    wait_seconds: Annotated[int, typer.Option(min=0)] = 0,
    root: Path = Path("."),
):
    """Render a completed UTC week from saved analyses; send only on request."""
    from .weekly import acquire_weekly_lock, build_weekly, week_bounds

    root, cfg = setup(root)
    start, end = week_bounds(date.fromisoformat(week_start) if week_start else None)
    with acquire_weekly_lock(root, wait_seconds):
        path = build_weekly(root, cfg, start, end, send_email)
    typer.echo(f"Report: {path / 'report.html'}")


@group.command("inventory")
def group_inventory_command(
    snapshot: Path | None = None,
    bibcodes: Path | None = None,
    overrides: Path | None = None,
    root: Path = Path("."),
):
    """Fetch the full SciX list or prepare a previously fetched snapshot."""
    from collections import Counter
    from .core import save
    from .group_library import GROUP_STATE, fetch_snapshot, group_inventory, write_inventory

    if snapshot and bibcodes:
        raise typer.BadParameter("Use either --snapshot or --bibcodes")
    root, _ = setup(root)
    state = root / GROUP_STATE
    with lock(root):
        source = (
            json.loads(snapshot.read_text())
            if snapshot
            else fetch_snapshot(bibcodes=bibcodes.read_text().split() if bibcodes else None)
        )
        decisions = json.loads(overrides.read_text()) if overrides else None
        entries, works = group_inventory(source, decisions)
        save(state / "scix-snapshot.json", source)
        save(state / "works.json", works)
        save(state / "entries.json", entries)
        progress = state / "progress.json"
        write_inventory(state, entries, json.loads(progress.read_text()) if progress.exists() else {})
    typer.echo(str(dict(Counter(row["status"] for row in entries))))
    typer.echo(str(state / "inventory.csv"))


@group.command("stage")
def group_stage(limit: Annotated[int | None, typer.Option(min=1)] = None, root: Path = Path(".")):
    """Stage eligible full texts without changing the active topics."""
    from .group_library import GROUP_STATE, stage_works, write_inventory

    root, cfg = setup(root)
    state = root / GROUP_STATE
    with lock(root):
        progress_path = state / "progress.json"
        progress = json.loads(progress_path.read_text()) if progress_path.exists() else {}
        entries = json.loads((state / "entries.json").read_text())
        works = json.loads((state / "works.json").read_text())
        net = Network(root, cfg.arxiv.delay_seconds, arxiv_use_proxy=cfg.arxiv.use_proxy)
        counts = stage_works(root, cfg, net, works, progress, limit)
        write_inventory(state, entries, progress)
    typer.echo(str(dict(counts)))


@group.command("suggest-topics")
def group_suggest_topics(root: Path = Path(".")):
    """Build contribution cards and propose a topic table for group review."""
    from .group_library import GROUP_STATE, suggest_topics

    root, cfg = setup(root)
    approved = root / GROUP_STATE / "topics.approved.json"
    with lock(root):
        llm = LLM(cfg, root, Network(root))
        suggest_topics(root, cfg, llm, json.loads(approved.read_text()) if approved.exists() else None)
    typer.echo(str(root / GROUP_STATE / "topics.proposed.json"))


@group.command("apply-topics")
def group_apply_topics(specification: Path, root: Path = Path(".")):
    """Activate staged papers using an approved topic table."""
    from .group_library import apply_topics

    root, cfg = setup(root)
    with lock(root):
        count = apply_topics(root, cfg, json.loads(specification.read_text()))
    typer.echo(f"Activated {count} group papers")


@app.command("usage")
def usage_report(
    date_: Annotated[str | None, typer.Option("--date")] = None,
    from_: Annotated[str | None, typer.Option("--from")] = None,
    to: Annotated[str | None, typer.Option("--to")] = None,
    root: Path = Path("."),
):
    """Summarize recorded API tokens (all time, one day, or an inclusive date range)."""
    from .usage import read_usage

    if date_ and (from_ or to):
        raise typer.BadParameter("Use --date or --from/--to")
    try:
        start = date.fromisoformat(date_ or from_) if date_ or from_ else None
        end = date.fromisoformat(date_ or to) if date_ or to else None
    except ValueError:
        raise typer.BadParameter("Dates must be YYYY-MM-DD") from None
    if start and end and start > end:
        raise typer.BadParameter("--from must not exceed --to")
    root, cfg = setup(root)
    typer.echo(json.dumps(read_usage(root, start, end, cfg.schedule.timezone), indent=2))


@app.command()
def doctor(root: Path = Path("."), network: bool = False):
    """Inspect configuration without exposing secrets or sending mail."""
    root, cfg = setup(root)
    result = {
        "root": str(root),
        "arxiv_categories": cfg.arxiv.categories,
        "arxiv_use_proxy": cfg.arxiv.use_proxy,
        "mineru_provider": cfg.mineru.provider,
        "llm_workers": cfg.llm.workers,
        "requests_per_minute": cfg.llm.requests_per_minute,
        "thinking": cfg.llm.thinking,
        "card_batch_size": cfg.retrieval.card_batch_size,
        "direction_status": [
            json.loads(p.read_text()) for p in (root / "index/directions").glob("*/status.json")
        ],
        "variables_present": {
            v: bool(os.environ.get(v))
            for v in [
                cfg.llm.api_key_env,
                cfg.email.username_env,
                cfg.email.password_env,
                cfg.mineru.api_key_env,
            ]
        },
        "library_papers": len(list((root / cfg.library.root).glob("*/*/paper.md"))),
        "topics": sorted(p.name for p in (root / cfg.library.root).glob("*") if p.is_dir()),
        "dotenv_private": not (root / ".env").exists() or ((root / ".env").stat().st_mode & 0o077) == 0,
    }
    try:
        mail_settings(cfg)
        result["mail_config"] = "ready (not authenticated)"
    except RuntimeError:
        result["mail_config"] = "incomplete"
    if network:
        with lock(root):
            net = Network(root, arxiv_use_proxy=cfg.arxiv.use_proxy)
            llm = LLM(cfg, root, net)
            result["available_models"] = llm.models()
            result["selected_model"] = llm.resolve()
            result["arxiv_http"] = net.request(
                "GET", "https://export.arxiv.org/api/query", arxiv=True, params={"id_list": "2501.00001"}
            ).status_code
    typer.echo(json.dumps(result, ensure_ascii=False, indent=2))


@mail.command("test")
def mail_test(root: Path = Path(".")):
    """Send one test message only to configured recipients."""
    from datetime import datetime, timezone

    root, cfg = setup(root)
    with lock(root, "mail-test"):
        folder = (
            root / "output/runs" / (datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ") + "_mail_test")
        )
        folder.mkdir(parents=True)
        (folder / "report.md").write_text("cite-my-paper email test: sent only to configured recipients.")
        (folder / "report.html").write_text(
            "<h1>cite-my-paper email test</h1><p>SMTP test for configured recipients only.</p>"
        )
        data = send_mail(cfg, Store(root), folder, test=True)
        typer.echo(data["status"])


def main():
    from .pipeline import safe_error

    try:
        app()
    except (RuntimeError, OSError, ValueError) as exc:
        typer.echo("Error: " + safe_error(exc), err=True)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
