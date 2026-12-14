from datetime import date
import json
from unittest.mock import Mock

import httpx
import pytest
from typer.testing import CliRunner

from cite_my_paper.arxiv import check_citation, fulltext, parse_pdf_text
from cite_my_paper.cli import app
from cite_my_paper.core import Config, Store
from cite_my_paper.queue_state import record, status
from cite_my_paper.recovery import recover
from cite_my_paper.science import Analysis, CapsuleNotes
from cite_my_paper.weekly import prepare_rows
from test_hierarchy import FakeLLM, pair


def paper(v=1, day="2026-12-01"):
    ident = f"2611.34789v{v}"
    return dict(
        id=ident,
        base_id="2611.34789",
        published="2026-12-01",
        updated=day,
        url="https://arxiv.org/abs/" + ident,
        title="Example",
        abstract="Example",
    )


def test_pdf_fallback(tmp_path, monkeypatch):
    net = Mock()
    p = paper()

    def fetch(method, url, **kwargs):
        assert kwargs["arxiv"]
        r = httpx.Response(
            404 if "/html/" in url else 200,
            request=httpx.Request(method, url),
            content=b"%PDF-1.7" if "/pdf/" in url else b"abstract",
        )
        r.raise_for_status()
        return r

    net.request.side_effect = fetch
    raw = (
        "Corresponding author: Alice (alice@example.org)\n"
        + "Science. " * 100
        + "\nReferences\nChen, J. 2025 10.111/example"
    )
    monkeypatch.setattr("cite_my_paper.arxiv.subprocess.run", lambda *a, **kw: Mock(stdout=raw.encode()))
    result = fulltext(tmp_path, net, p)
    assert result["url"] == "https://arxiv.org/pdf/2611.34789v1"
    assert result["contacts"][0]["author"] == "Alice"
    assert check_citation(dict(title="X", doi="10.111/example"), result)["status"] == "cited"
    assert check_citation(dict(title="Y"), result)["status"] == "unknown"
    assert fulltext(tmp_path, net, p) == result and net.request.call_count == 3
    with pytest.raises(ValueError):
        parse_pdf_text("arXiv:2611.34789v2 [astro-ph]" + raw, result["url"])


def test_cooldown_no_pdf(tmp_path):
    net = Mock()
    net.request.side_effect = RuntimeError("HTTP 429 from arXiv")
    with pytest.raises(RuntimeError, match="429"):
        fulltext(tmp_path, net, paper())
    assert net.request.call_count == 1


def test_resume_duplicate_conflict_and_singleton_retries(tmp_path):
    llm = FakeLLM()
    llm.root = tmp_path
    payload = {"authored_cards": [{"paper_id": i} for i in "abc"]}
    llm.ask = Mock(
        side_effect=[
            Analysis(summary="first", pairs=[pair(i) for i in ids], suggested_message="")
            for ids in ["abbx", "", "", ""]
        ]
    )
    with pytest.raises(RuntimeError, match="coverage incomplete"):
        recover(llm, "Compare", payload, Analysis)
    assert [[c["paper_id"] for c in args[1]["authored_cards"]] for args, _ in llm.ask.call_args_list] == [
        list("abc"),
        list("bc"),
        ["b"],
        ["c"],
    ]
    resumed = FakeLLM()
    resumed.root = tmp_path
    result = recover(resumed, "Compare", payload, Analysis)
    assert [p.paper_id for p in result.pairs] == list("abc")
    assert resumed.calls[0][1]["authored_cards"] == payload["authored_cards"][1:]


def test_capsule_shorter_prompt():
    llm = FakeLLM()
    llm.ask = Mock(
        side_effect=[
            RuntimeError("Invalid structured model output"),
            CapsuleNotes(findings=["x"], evidence=[], limitations=[]),
        ]
    )
    assert recover(llm, "Read", {}, CapsuleNotes).findings == ["x"]
    assert "250 characters" in llm.ask.call_args.args[0]


def test_failed_after_distinct_days_and_manual_recovery(tmp_path, monkeypatch):
    store = Store(tmp_path)
    store.upsert(paper())
    row = store.rows()[0]
    for day, reason, expected in [
        (1, "HTTP 404", "Pending"),
        (1, "HTTP 404", "Pending"),
        (2, "HTTP 429", "Pending"),
        (3, "ReadTimeout", "Pending"),
        (4, "HTTP 404", "Pending"),
        (5, "HTTP 404", "Failed"),
    ]:
        monkeypatch.setattr("cite_my_paper.queue_state.utcnow", lambda d=day: f"2026-12-0{d}T00:00:00+00:00")
        result = record(store, row, {"stage": "fulltext", "error": reason}, "Asia/Shanghai", True, True)
        assert result["status"] == expected
    execute = Mock()
    monkeypatch.setattr("cite_my_paper.cli.execute", execute)
    args = ["digest", "retry", "--root", str(tmp_path)]
    runner = CliRunner()
    assert runner.invoke(app, args).exit_code == 0
    execute.assert_not_called()
    assert (
        runner.invoke(app, args + ["--failed", "--from", "2026-12-01", "--to", "2026-12-01"]).exit_code == 0
    )
    assert execute.call_args.kwargs["retry_papers"] == [paper()]
    assert not execute.call_args.kwargs.get("send")
    row["screened"] = json.dumps({"complete": True, "matches": []})
    assert record(store, row, None, "Asia/Shanghai", True, True)["status"] == "Screened out"


def test_weekly_stale_revision_and_cutoff(tmp_path):
    store = Store(tmp_path)
    start, end = date(2026, 12, 7), date(2026, 12, 13)
    store.upsert(paper())
    store.upsert(paper(2, "2026-12-14"))
    store.update(paper(2)["id"], screened={"complete": True, "matches": []})
    pending = {paper()["id"]}
    audit = {}
    assert prepare_rows(store, Config(), start, end, set(), pending, audit)[3] == 1
    store.upsert(paper(2, "2026-12-04"))
    assert prepare_rows(store, Config(), start, end, set(), pending, audit)[3] == 0
    assert audit["superseded_ids"] == list(pending)


def test_uncertain_is_pending():
    assert (
        status(
            {
                "screened": json.dumps({"complete": True, "matches": [{"relevance": 0, "uncertain": True}]}),
                "analysis": None,
            }
        )
        == "Pending"
    )


def test_invalid_connection_type_preserves_valid_rows():
    from cite_my_paper.recovery import valid_items

    broken = {**pair("b"), "connection_type": "wrong"}
    doc = {"summary": "x", "pairs": [pair("a"), broken, pair("b"), pair("c")]}
    result = valid_items(json.dumps(doc), Analysis)
    assert [p.paper_id for p in result.pairs] == ["a", "c"]
    assert result.suggested_message == ""
    assert valid_items(json.dumps(doc)[:-1], Analysis) is None


def test_manual_recovery_closes_backlog_without_crediting_discovery(tmp_path):
    from cite_my_paper.weekly import weekly_runs
    from cite_my_paper.core import save, jsonl

    cfg = Config()
    for suffix, day in [("daily", "2026-12-01"), ("retry", "2026-12-08")]:
        folder = tmp_path / "output/runs" / (day + "_" + suffix)
        save(
            folder / "run.json",
            dict(
                created=day,
                status="completed",
                config=cfg.model_dump(),
                digest_date=day,
                usage=[{}],
                discovery_status="saved",
            ),
        )
        jsonl(folder / "queue.jsonl", [{"id": "abc", "pending": suffix == "daily"}])
    missing, usage, catchup, pending = weekly_runs(tmp_path, cfg, date(2026, 12, 7), date(2026, 12, 13))
    assert len(missing) == 7 and not usage and catchup == {"abc"} and not pending
    assert weekly_runs(tmp_path, cfg, date(2026, 12, 14), date(2026, 12, 20))[2:] == (set(), set())


def test_retry_command_resumes_latest_version_without_discovery_or_email(
    tmp_path, monkeypatch, offline_routing
):
    from conftest import sync_result
    from test_hierarchy import card
    from cite_my_paper import pipeline

    store = Store(tmp_path)
    store.upsert(paper())
    store.upsert(paper(2, "2026-12-03"))
    store.set("discovered_until", "2026-12-12")
    monkeypatch.setattr(pipeline, "sync_library", lambda *args: sync_result([card(1)]))
    monkeypatch.setattr(pipeline, "LLM", lambda *args, **kw: FakeLLM())
    discover = Mock(side_effect=AssertionError())
    mail = Mock(side_effect=AssertionError())
    monkeypatch.setattr(pipeline, "discover", discover)
    monkeypatch.setattr(pipeline, "send_mail", mail)
    monkeypatch.setattr(
        "cite_my_paper.workflow.screen", lambda llm, ps, cs: {p["id"]: {"matches": []} for p in ps}
    )
    args = ["digest", "retry", "--root", str(tmp_path), "--id", "2611.34789"]
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.exception
    folder = next((tmp_path / "output/runs").glob("*_retry"))
    queue = [json.loads(line) for line in (folder / "queue.jsonl").read_text().splitlines()]
    assert [(i["id"], i["status"]) for i in queue] == [
        (paper(2)["id"], "Screened out"),
        (paper()["id"], "Superseded"),
    ]
    assert store.get("discovered_until") == "2026-12-12"
    assert "No matching" in CliRunner().invoke(app, args).output
    discover.assert_not_called()
    mail.assert_not_called()
