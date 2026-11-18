from conftest import sync_result

import json
from datetime import date
from unittest.mock import Mock

import pytest

from typer.testing import CliRunner

from cite_my_paper.arxiv import check_citation, in_dates, parse_atom, parse_html
from cite_my_paper.cli import app
from cite_my_paper.core import Config, Store, lock
from cite_my_paper.pipeline import execute
from cite_my_paper.reporting import send_mail
from cite_my_paper.science import chunks, screen, verify_evidence


pytestmark = pytest.mark.usefixtures("offline_routing")


def sample_card(ident="ours"):
    return {
        "paper_id": ident,
        "title": "Our contribution",
        "hash": "x",
        "doi": "10.x/ours",
        "topic": "test",
        "card": {
            "summary": "Related research",
            "contributions": ["A method"],
            "keywords": ["related"],
            "methods": ["A method"],
            "relevant_scenarios": ["Related research"],
        },
    }


@pytest.fixture(autouse=True)
def offline_drafts(monkeypatch):
    monkeypatch.setattr("cite_my_paper.pipeline.draft_message", lambda *args: "Test draft")


HTML = (
    """<html><article class="ltx_document"><h1>Test paper</h1>
<div>Corresponding author Alice <a href="mailto:alice@example.org">alice@example.org</a></div>
<section class="ltx_section" id="S1"><h2>1 Results</h2><p>"""
    + "Important scientific observation. " * 30
    + """</p><math alttext="E=(1+z)Eobs">wrong</math></section>
<section class="ltx_bibliography"><h2>References</h2><ul><li class="ltx_bibitem">Chen 2025,
<a href="https://doi.org/10.1234/example">DOI</a></li></ul></section><script>secretCommand()</script></article></html>"""
)


def test_html_preserves_math_refs_contacts():
    full = parse_html(HTML, "https://arxiv.org/html/2501.00001v1")
    assert "E=(1+z)Eobs" in full["text"]
    assert "secretCommand" not in full["text"]
    assert full["references_available"]
    assert full["contacts"][0]["corresponding_explicit"]
    assert full["sections"][0]["anchor"] == "S1"
    assert check_citation({"doi": "10.1234/example", "title": "X"}, full)["status"] == "cited"


def test_no_html_and_unknown_refs():
    with pytest.raises(ValueError):
        parse_html("<html>Unavailable</html>", "https://arxiv.org")
    assert check_citation({"doi": "X"}, None)["status"] == "unknown"
    assert check_citation({"title": "X"}, {"references_available": False})["status"] == "unknown"


def test_citation_title_and_ambiguous():
    card = {
        "title": "A Specific and Rather Long Research Title",
        "authors": ["Chen, Shi-Jiang"],
        "year": 2025,
    }
    full = {"references_available": True, "references": [{"text": card["title"], "links": []}]}
    assert check_citation(card, full)["status"] == "cited"
    full["references"][0]["text"] = "Chen et al. 2025, ApJ 980, 23"
    assert check_citation(card, full)["status"] == "unknown"
    full["references"][0]["text"] = "Smith 2024"
    assert check_citation(card, full)["status"] == "not_found"


def test_chunking_never_drops_content():
    text = ("abc\n" * 1000) + "END"
    assert "".join(c["text"] for c in chunks(text, 123)) == text
    assert verify_evidence([{"quote": "absent", "location": "1"}], text)[0]["verified"] is False


def test_dates_inclusive_and_revision():
    p = {"published": "2025-01-01T00:00:00Z", "updated": "2025-01-03T23:59:59Z"}
    assert in_dates(p, date(2025, 1, 1), date(2025, 1, 1), False)
    assert in_dates(p, date(2025, 1, 3), date(2025, 1, 3), True)
    assert not in_dates(p, date(2025, 1, 3), date(2025, 1, 3), False)


def test_atom_id_and_dedup_shape():
    xml = """<feed xmlns="http://www.w3.org/2005/Atom"><entry><id>http://arxiv.org/abs/2501.00001v2</id><title>A\n title</title><summary>Abstract</summary><published>2025-01-01</published><updated>2025-01-03</updated><author><name>A</name></author><category term="astro-ph.HE"/></entry></feed>"""
    rows, total = parse_atom(xml)
    assert total == 1 and rows[0]["base_id"] == "2501.00001"
    assert rows[0]["title"] == "A title"


def test_store_and_lock(tmp_path):
    store = Store(tmp_path)
    store.upsert({"id": "x"})
    store.update("x", screened={"matches": []}, context="v1")
    store.upsert({"id": "x", "title": "new"})
    assert len(store.rows()) == 1
    assert json.loads(store.rows()[0]["screened"]) == {"matches": []}
    with lock(tmp_path):
        with pytest.raises(RuntimeError):
            with lock(tmp_path):
                pass


def test_cli_exclusive_dates():
    runner = CliRunner()
    assert runner.invoke(app, ["run", "--date", "2025-01-01", "--daily"]).exit_code != 0
    assert runner.invoke(app, ["run", "--from", "2025-01-01"]).exit_code != 0
    assert runner.invoke(app, ["run", "--date", "wrong"]).exit_code != 0


def test_mail_only_configured_recipients(tmp_path, monkeypatch):
    monkeypatch.setenv("USTC_MAIL", "owner@example.org")
    monkeypatch.setenv("USTC_MAIL_SMTP_PASSWORD", "not-a-real-password")
    (tmp_path / "report.html").write_text("Author: outsider@example.org")
    (tmp_path / "report.md").write_text("Author: outsider@example.org")
    (tmp_path / "email.html").write_text("<p>Compact digest</p>")
    (tmp_path / "email.txt").write_text("Compact digest")
    smtp = Mock()
    smtp.send_message.return_value = {}
    factory = Mock()
    factory.return_value.__enter__ = Mock(return_value=smtp)
    factory.return_value.__exit__ = Mock(return_value=False)
    monkeypatch.setattr("cite_my_paper.reporting.smtplib.SMTP_SSL", factory)
    store = Store(tmp_path)
    result = send_mail(Config(), store, tmp_path)
    assert result["status"] == "sent"
    assert smtp.send_message.call_args.kwargs["to_addrs"] == ["owner@example.org"]
    with pytest.raises(RuntimeError):
        send_mail(Config(), store, tmp_path)


def test_mail_uncertain_no_resend(tmp_path, monkeypatch):
    monkeypatch.setenv("USTC_MAIL", "owner@example.org")
    monkeypatch.setenv("USTC_MAIL_SMTP_PASSWORD", "password")
    (tmp_path / "report.html").write_text("test")
    (tmp_path / "report.md").write_text("test")
    (tmp_path / "email.html").write_text("<p>Compact digest</p>")
    (tmp_path / "email.txt").write_text("Compact digest")
    smtp = Mock()
    smtp.send_message.side_effect = OSError("dropped after DATA")
    factory = Mock()
    factory.return_value.__enter__ = Mock(return_value=smtp)
    factory.return_value.__exit__ = Mock(return_value=False)
    monkeypatch.setattr("cite_my_paper.reporting.smtplib.SMTP_SSL", factory)
    store = Store(tmp_path)
    with pytest.raises(RuntimeError):
        send_mail(Config(), store, tmp_path)
    assert json.loads((tmp_path / "delivery.json").read_text())["status"] == "unknown"
    with pytest.raises(RuntimeError):
        send_mail(Config(), store, tmp_path)
    assert smtp.send_message.call_count == 1


def test_queue_budget_and_abstract_retention(tmp_path, monkeypatch):
    cfg = Config(limits={"max_fulltext_reviews_per_run": 1})
    card = sample_card()
    papers = [
        {
            "id": f"2501.0000{i}v1",
            "base_id": f"2501.0000{i}",
            "title": f"Candidate {i}",
            "abstract": "Related",
            "updated": "2025-01-01",
            "published": "2025-01-01",
            "url": f"https://arxiv.org/abs/2501.0000{i}v1",
        }
        for i in range(3)
    ]
    monkeypatch.setattr("cite_my_paper.pipeline.sync_library", lambda *a: sync_result([card]))
    monkeypatch.setattr("cite_my_paper.pipeline.LLM.resolve", lambda self: "test-model")
    monkeypatch.setattr("cite_my_paper.pipeline.discover", lambda *a: papers)
    monkeypatch.setattr(
        "cite_my_paper.workflow.screen",
        lambda llm, ps, cs: {
            p["id"]: {
                "id": p["id"],
                "matches": [
                    {
                        "paper_id": "ours",
                        "connection_type": "specific_method",
                        "relevance": 2,
                        "contact_value": 2,
                        "reason": "Method link",
                        "uncertain": True,
                    }
                ],
            }
            for p in ps
        },
    )
    fetch = Mock(side_effect=ValueError("HTML unavailable"))
    monkeypatch.setattr("cite_my_paper.pipeline.fulltext", fetch)
    folder = execute(tmp_path, cfg, start=date(2025, 1, 1), end=date(2025, 1, 1))
    run = json.loads((folder / "run.json").read_text())
    assert fetch.call_count == 1
    assert run["pending"] == 3 and run["fulltext"] == 0
    assert len(list((folder / "analyses").glob("*.json"))) == 3
    assert "abstract-only" in (folder / "report.html").read_text()
    assert "Method link" in (folder / "report.html").read_text()


def test_discovery_failure_does_not_advance(tmp_path, monkeypatch):
    store = Store(tmp_path)
    store.set("discovered_until", "2025-01-01")
    monkeypatch.setattr("cite_my_paper.pipeline.sync_library", lambda *a: sync_result([sample_card()]))
    monkeypatch.setattr("cite_my_paper.pipeline.LLM.resolve", lambda self: "test")
    monkeypatch.setattr("cite_my_paper.pipeline.discover", Mock(side_effect=RuntimeError("API down")))
    cfg = Config(email={"enabled": False})
    folder = execute(tmp_path, cfg, daily=True)
    assert Store(tmp_path).get("discovered_until") == "2025-01-01"
    assert json.loads((folder / "run.json").read_text())["errors"] == 1


def test_structured_missing_ids_rejected():
    from cite_my_paper.science import Screening

    llm = Mock()
    llm.ask.return_value = Screening(papers=[])
    with pytest.raises(RuntimeError):
        screen(llm, [{"id": "one"}], [])


def test_invalid_mailto_filtered_and_author_association():
    html = HTML.replace(
        '<div>Corresponding author Alice <a href="mailto:alice@example.org">alice@example.org</a></div>',
        '<div class="ltx_creator ltx_role_author"><span class="ltx_personname">Alice Smith</span>'
        '<a href="mailto:[">[</a><a href="mailto:"></a>'
        '<span>Corresponding author <a href="mailto:alice@example.org">email</a></span></div>',
    )
    full = parse_html(html, "https://arxiv.org/html/2501.00001v1")
    assert len(full["contacts"]) == 1
    assert full["contacts"][0]["author"] == "Alice Smith"
    assert full["contacts"][0]["email"] == "alice@example.org"
    assert full["contacts"][0]["corresponding_explicit"]


def test_config_recipient_header_injection(monkeypatch):
    from cite_my_paper.reporting import mail_settings

    monkeypatch.setenv("USTC_MAIL", "owner@example.org\nBcc: other@example.org")
    monkeypatch.setenv("USTC_MAIL_SMTP_PASSWORD", "password")
    with pytest.raises(RuntimeError):
        mail_settings(Config())


def test_daily_overlap_and_missing_days(tmp_path):
    from cite_my_paper.pipeline import date_range
    from datetime import datetime, timezone, timedelta

    store = Store(tmp_path)
    cfg = Config()
    store.set("discovered_until", "2025-01-08")
    start, end = date_range(None, None, True, store, cfg)
    assert start == date(2025, 1, 6)
    assert end == datetime.now(timezone.utc).date() - timedelta(days=1)


def test_retry_does_not_starve_unattempted_candidates(tmp_path, monkeypatch):
    import cite_my_paper.pipeline as pipeline

    cfg = Config(limits={"max_fulltext_reviews_per_run": 1})
    card = sample_card()
    papers = [
        {
            "id": f"2501.0000{i}v1",
            "base_id": f"2501.0000{i}",
            "title": f"Candidate {i}",
            "abstract": "Related",
            "updated": "2025-01-01",
            "published": "2025-01-01",
            "url": f"https://arxiv.org/abs/2501.0000{i}v1",
        }
        for i in range(2)
    ]
    monkeypatch.setattr(pipeline, "sync_library", lambda *a: sync_result([card]))
    monkeypatch.setattr(pipeline.LLM, "resolve", lambda self: "test-model")
    monkeypatch.setattr(pipeline, "discover", lambda *a: papers)
    monkeypatch.setattr(
        "cite_my_paper.workflow.screen",
        lambda llm, ps, cs: {
            p["id"]: {
                "id": p["id"],
                "matches": [
                    {
                        "paper_id": "ours",
                        "connection_type": "specific_method",
                        "relevance": 2,
                        "contact_value": 2,
                        "reason": "Link",
                        "uncertain": True,
                    }
                ],
            }
            for p in ps
        },
    )
    fetch = Mock(side_effect=ValueError("HTML unavailable"))
    monkeypatch.setattr(pipeline, "fulltext", fetch)
    pipeline.execute(tmp_path, cfg, start=date(2025, 1, 1), end=date(2025, 1, 1))
    first = fetch.call_args.args[2]["id"]
    pipeline.execute(tmp_path, cfg, start=date(2025, 1, 1), end=date(2025, 1, 1))
    second = fetch.call_args.args[2]["id"]
    assert first != second


def test_daily_only_latest_revision(tmp_path, monkeypatch):
    import cite_my_paper.pipeline as pipeline

    cfg = Config(email={"enabled": False})
    store = Store(tmp_path)
    for version in [1, 2]:
        store.upsert(
            {
                "id": f"2501.00001v{version}",
                "base_id": "2501.00001",
                "updated": f"2025-01-0{version}",
                "published": "2025-01-01",
                "title": "Paper",
                "abstract": "Unrelated",
                "url": "https://arxiv.org/abs/2501.00001",
            }
        )
    monkeypatch.setattr(pipeline, "sync_library", lambda *a: sync_result([sample_card()]))
    monkeypatch.setattr(pipeline.LLM, "resolve", lambda self: "test")
    monkeypatch.setattr(pipeline, "discover", lambda *a: [])
    seen = []

    def screening(llm, ps, cs):
        seen.extend(p["id"] for p in ps)
        return {p["id"]: {"id": p["id"], "matches": []} for p in ps}

    monkeypatch.setattr("cite_my_paper.workflow.screen", screening)
    pipeline.execute(tmp_path, cfg, daily=True)
    assert seen == ["2501.00001v2"]


def test_revision_of_old_submission_discovered(tmp_path):
    from cite_my_paper.arxiv import discover

    def atom(entries):
        body = "".join(
            f"<entry><id>https://arxiv.org/abs/{ident}</id><title>{ident}</title><summary>A</summary>"
            f"<published>{pub}T00:00:00Z</published><updated>{upd}T00:00:00Z</updated></entry>"
            for ident, pub, upd in entries
        )
        return f'<feed xmlns="http://www.w3.org/2005/Atom">{body}</feed>'

    net = Mock()
    net.request.side_effect = [
        Mock(text=atom([("2501.00001v1", "2025-01-03", "2025-01-03")])),
        Mock(
            text=atom(
                [
                    ("2412.00001v3", "2024-12-01", "2025-01-03"),
                    ("2501.00001v1", "2025-01-03", "2025-01-03"),
                    ("2412.00002v1", "2024-12-01", "2024-12-01"),
                ]
            )
        ),
    ]
    rows = discover(tmp_path, Config(), net, date(2025, 1, 3), date(2025, 1, 3))
    assert {p["id"] for p in rows} == {"2501.00001v1", "2412.00001v3"}
    assert net.request.call_args_list[1].kwargs["params"]["sortOrder"] == "descending"
    assert "lastUpdatedDate:[" not in net.request.call_args_list[0].kwargs["params"]["search_query"]
    assert discover(tmp_path, Config(), net, date(2025, 1, 3), date(2025, 1, 3)) == rows
    assert net.request.call_count == 2


def test_full_analysis_includes_end_of_paper():
    from cite_my_paper.science import Analysis, analyze

    llm = Mock()
    llm.ask.return_value = Analysis(summary="Summary", pairs=[], suggested_message="")
    full = "Scientific content. " * 2000 + "END_OF_FULL_PAPER"
    result = analyze(llm, {"title": "New study"}, full, [])
    assert llm.ask.call_args.args[1]["full_text"].endswith("END_OF_FULL_PAPER")
    assert result["coverage"]["complete"]
    assert result["coverage"]["characters"] == len(full)


def test_report_escapes_untrusted_paper_html(tmp_path):
    from cite_my_paper.reporting import report

    row = {
        "paper": {
            "id": "2501.00001v1",
            "title": "<script>bad()</script>",
            "url": "https://arxiv.org/abs/2501.00001v1",
            "updated": "2025-01-01",
        },
        "level": "abstract-only",
        "summary": "<img onerror=bad()>",
        "pairs": [],
        "contacts": [],
        "suggested_message": "",
    }
    run = {
        "start": "2025-01-01",
        "end": "2025-01-01",
        "created": "now",
        "discovered": 1,
        "queued": 1,
        "fulltext": 0,
        "pending": 1,
        "errors": 0,
    }
    report(tmp_path, run, [row], Config())
    html = (tmp_path / "report.html").read_text()
    assert "<script>bad()" not in html
    assert "&lt;script&gt;" in html


def test_notified_signature_changes_on_new_citation():
    from cite_my_paper.reporting import signature

    row = {
        "paper": {"id": "2501.00001v1"},
        "level": "fulltext",
        "summary": "Same result",
        "pairs": [{"citation": {"status": "not_found"}}],
    }
    original = signature(row)
    row["pairs"][0]["citation"]["status"] = "cited"
    assert original != signature(row)


def test_analysis_schema_rejects_incoming_id_as_authored_id():
    from cite_my_paper.science import analyze
    from pydantic import ValidationError

    llm = Mock()

    def check_schema(purpose, payload, schema):
        with pytest.raises(ValidationError):
            schema.model_validate(
                {
                    "summary": "Summary",
                    "pairs": [
                        {
                            "paper_id": "2501.00001v1",
                            "connection_type": "specific_method",
                            "relevance": 2,
                            "contact_value": 2,
                            "citation_scenario": "Comparison",
                            "relationship": "Indirect",
                            "reason": "Reason",
                            "evidence": [],
                            "limitations": [],
                        }
                    ],
                    "suggested_message": "",
                }
            )
        return schema.model_validate({"summary": "Summary", "pairs": [], "suggested_message": ""})

    llm.ask.side_effect = check_schema
    result = analyze(llm, {"id": "2501.00001v1"}, "Full paper text", [sample_card("our-directory-id")])
    assert result["pairs"] == []


def test_author_year_ambiguity_with_given_name_first():
    full = {
        "references_available": True,
        "references": [{"text": "Chen et al. (2026), ApJL 1012 L7", "links": []}],
    }
    result = check_citation(
        {"title": "Local Analogs of Little Red Dots", "authors": ["Shi-Jiang Chen"], "year": 2026}, full
    )
    assert result["status"] == "unknown"


def test_library_accepts_relative_project_root(tmp_path, monkeypatch):
    from pathlib import Path
    from cite_my_paper.science import load_library

    p = tmp_path / "library" / "LRD" / "our-paper"
    p.mkdir(parents=True)
    (p / "paper.md").write_text("# Our paper\nScientific contribution")
    monkeypatch.chdir(tmp_path)
    papers = load_library(Path("."), Config())
    assert papers[0]["path"] == "library/LRD/our-paper/paper.md"
    assert papers[0]["topic"] == "LRD"


def test_screen_rejects_generic_methods_even_when_uncertain():
    from cite_my_paper.science import passes_screen

    assert not passes_screen({"relevance": 2, "connection_type": "generic_method", "uncertain": True})
    assert not passes_screen({"relevance": 1, "connection_type": "physical_mechanism", "uncertain": True})
    assert passes_screen({"relevance": 2, "connection_type": "physical_mechanism", "uncertain": True})
    assert passes_screen({"relevance": 3, "connection_type": "specific_method", "uncertain": False})
    assert not passes_screen({"relevance": 4, "connection_type": "unrelated", "uncertain": True})


def test_english_report_and_collapsed_generic_audit(tmp_path):
    from cite_my_paper.reporting import report

    row = {
        "paper": {
            "id": "2501.00001v1",
            "title": "Generic Bayesian method",
            "url": "https://arxiv.org/abs/2501.00001v1",
            "updated": "2025-01-01",
        },
        "level": "fulltext",
        "summary": "Generic methods only.",
        "pairs": [
            {
                "paper_id": "ours",
                "connection_type": "generic_method",
                "relevance": 2,
                "contact_value": 2,
                "citation": {"status": "not_found"},
                "reason": "Generic statistics",
                "citation_scenario": "Not a concrete scientific link",
                "evidence": [],
                "limitations": [],
            }
        ],
        "contacts": [],
        "suggested_message": "",
    }
    run = {
        "start": "2025-01-01",
        "end": "2025-01-01",
        "created": "now",
        "discovered": 1,
        "queued": 1,
        "fulltext": 1,
        "pending": 0,
        "errors": 0,
    }
    report(tmp_path, run, [row], Config())
    html = (tmp_path / "report.html").read_text()
    assert '<html lang="en">' in html
    assert "<summary>Excluded after review (audit) (1)</summary>" in html
    assert "Generic Bayesian method" in html
    assert "日期" not in html and "建议联系" not in html


def test_card_translation_keeps_evidence_and_archives_source(tmp_path):
    from cite_my_paper.science import translate_cards
    from cite_my_paper.core import save

    folder = tmp_path / "library" / "LRD" / "our-paper"
    folder.mkdir(parents=True)
    (folder / "paper.md").write_text("Original scientific paper")
    from cite_my_paper.core import digest

    original = {
        "paper_id": "our-paper",
        "topic": "LRD",
        "title": "Our paper",
        "hash": digest("Original scientific paper"),
        "card": {
            "summary": "原有总结",
            "contributions": ["原有贡献"],
            "methods": ["原有方法"],
            "keywords": ["关键词"],
            "relevant_scenarios": ["场景"],
            "evidence": [{"quote": "Original exact quote", "location": "Abstract", "verified": True}],
        },
    }
    save(tmp_path / "index/cards/our-paper.json", original)
    llm = Mock()
    llm.model = "test-model"
    llm.usage = []

    def translate(purpose, payload, schema):
        return schema.model_validate(
            {
                "cards": [
                    {
                        "paper_id": "our-paper",
                        "card": {
                            "summary": "English summary",
                            "contributions": ["Contribution"],
                            "methods": ["Method"],
                            "keywords": ["Keyword"],
                            "relevant_scenarios": ["Scenario"],
                            "evidence": [
                                {"quote": "Changed quote must not replace original", "location": "Unknown"}
                            ],
                        },
                    }
                ]
            }
        )

    llm.ask.side_effect = translate
    result = translate_cards(tmp_path, Config(), llm)
    assert result[0]["card"]["evidence"] == original["card"]["evidence"]
    assert result[0]["language"] == "en"
    assert list((tmp_path / "index/archive").glob("*/our-paper.json"))
    assert "English summary" in (tmp_path / "index/cards/our-paper.md").read_text()


def test_contact_affiliation_from_paper_not_context_dump(tmp_path):
    from cite_my_paper.reporting import report

    source = HTML.replace(
        '<div>Corresponding author Alice <a href="mailto:alice@example.org">alice@example.org</a></div>',
        '<div class="ltx_creator"><span class="ltx_personname">Alice Smith</span>'
        '<span class="ltx_role_affiliation">Affiliation: Paper University</span>'
        '<span class="ltx_role_email">Email: <a href="mailto:alice@example.org">alice@example.org</a></span></div>',
    )
    contact = parse_html(source, "https://arxiv.org/html/2501.00001v1")["contacts"][0]
    assert contact["author"] == "Alice Smith"
    assert contact["affiliation"] == "Paper University"
    contact["context"] = "VERBOSE_CONTEXT_MUST_NOT_BE_SHOWN"
    row = {
        "paper": {
            "id": "2501.00001v1",
            "title": "Study",
            "url": "https://arxiv.org/abs/2501.00001v1",
            "updated": "2025-01-01",
        },
        "level": "fulltext",
        "summary": "Result",
        "pairs": [],
        "contacts": [contact],
        "suggested_message": "",
    }
    run = {
        "start": "2025-01-01",
        "end": "2025-01-01",
        "created": "now",
        "discovered": 1,
        "queued": 1,
        "fulltext": 1,
        "pending": 0,
        "errors": 0,
    }
    report(tmp_path, run, [row], Config())
    for name in ["report.html", "report.md"]:
        text = (tmp_path / name).read_text()
        assert "Paper University" in text
        assert "VERBOSE_CONTEXT_MUST_NOT_BE_SHOWN" not in text
        assert "Corresponding-author status unconfirmed" not in text


def test_fresh_llm_bypasses_prior_generation_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("USTC_LLM_API_KEY", "fake-test-key")
    from pydantic import BaseModel
    from cite_my_paper.core import LLM

    class Result(BaseModel):
        value: int

    net = Mock()
    net.request.return_value.json.return_value = {
        "choices": [{"message": {"content": '{"value":1}'}, "finish_reason": "stop"}],
        "usage": {"total_tokens": 10},
    }
    cfg = Config()
    assert LLM(cfg, tmp_path, net).ask("test", {}, Result).value == 1
    assert LLM(cfg, tmp_path, net).ask("test", {}, Result).value == 1
    assert net.request.call_count == 1
    assert LLM(cfg, tmp_path, net, fresh=True).ask("test", {}, Result).value == 1
    assert net.request.call_count == 2
