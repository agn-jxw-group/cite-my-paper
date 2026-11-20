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
