import json
from datetime import date
from pathlib import Path
from unittest.mock import Mock

from cite_my_paper.core import Config, Store, save
from cite_my_paper.group_library import first_author, group_inventory, apply_topics, public_pdf, stage_works
from cite_my_paper.weekly import week_bounds, build_weekly
from cite_my_paper.reporting import build_message


def test_first_author_and_preprint_reconciliation():
    assert first_author(["Wang, Jun Xian"]) == ("matched", "Jun-Xian Wang")
    assert first_author(["Wang, J. X."]) == ("review", "")
    assert first_author(["Someone Else", "Cai, Zhen-Yi"]) == ("excluded", "")
    docs = {
        "journal": {
            "bibcode": "journal",
            "title": ["Study"],
            "author": ["Chen, Shi-Jiang"],
            "identifier": ["arXiv:2512.12345"],
            "doi": ["10.1111/example"],
            "property": ["REFEREED"],
        },
        "preprint": {
            "bibcode": "preprint",
            "title": ["Study"],
            "author": ["Shi Jiang Chen"],
            "identifier": ["arXiv:2512.12345v1"],
        },
        "coauthor": {"bibcode": "coauthor", "title": ["Other"], "author": ["C. Someone", "Chen, Shi-Jiang"]},
    }
    entries, works = group_inventory({"bibcodes": list(docs), "records": docs})
    assert [x["status"] for x in entries] == ["matched", "duplicate", "excluded"]
    assert len(works) == 1
    assert works[0]["ids"]["bibcodes"] == ["journal", "preprint"]
    assert works[0]["ids"]["arxiv"] == "2512.12345"


def test_reuse_md_stage_then_activate_multiple_topics(tmp_path):
    work = {
        "id": "known",
        "title": "Study",
        "authors": ["Chen, Shi-Jiang"],
        "year": 2025,
        "doi": "10.1111/example",
        "ids": {"arxiv": "", "bibcodes": ["journal"]},
    }
    item = tmp_path / "state/group-library/reuse/backup/source"
    item.mkdir(parents=True)
    (item / "paper.md").write_text("A complete test paper")
    save(item / "meta.json", {"doi": work["doi"]})
    net = Mock()
    assert stage_works(tmp_path, Config(), net, [work], {}) == {"staged": 1}
    net.request.assert_not_called()
    assert not list((tmp_path / "library").glob("*/*/paper.md"))
    proposal = {
        "approved": True,
        "topics": [
            {"name": "Topic A", "paper_ids": ["known"]},
            {"name": "Topic B", "paper_ids": ["known"]},
        ],
    }
    assert apply_topics(tmp_path, Config(), proposal) == 1
    assert apply_topics(tmp_path, Config(), proposal) == 1
    result = json.loads((tmp_path / "library/topic-a/known/meta.json").read_text())
    assert result["directions"] == ["topic-b"]


def test_verified_open_publisher_pdf_with_path_endpoint():
    url = "https://publisher.example/article/10.1234/example/pdf"
    link = {"access": "open", "url": url}
    work = {"ids": {"arxiv": ""}, "sources": [{"links_data": [link]}]}
    assert public_pdf(work) == url
    link["access"] = ""
    assert public_pdf(work) is None


def test_weekly_preview_deduplicates_versions_and_reports_uncovered_days(tmp_path):
    start, end = week_bounds(today=date(2026, 11, 30))
    assert (str(start), str(end)) == ("2026-11-23", "2026-11-29")
    cfg = Config(arxiv={"categories": ["astro-ph.GA"]})
    store = Store(tmp_path)
    for n, day in enumerate(("2026-11-25", "2026-11-26"), 1):
        paper = dict(
            id=f"1234.00001v{n}",
            base_id="1234.00001",
            title="Paper",
            url="https://arxiv.org/abs/1234.00001",
            published="2026-11-25",
            updated=day,
            categories=["astro-ph.GA"],
            abstract="An abstract",
        )
        store.upsert(paper)
        pair = dict(
            paper_id="example",
            relevance=3,
            connection_type="direct_science",
            contact_value=0,
            reason="A specific connection.",
            citation_scenario="Compare results.",
            evidence=[],
            limitations=[],
            citation={"status": "unknown"},
            uncertain=False,
        )
        store.update(
            paper["id"],
            screened={"matches": [pair], "complete": True},
            analysis={
                "level": "fulltext",
                "paper": paper,
                "directions": {"LRD": ["example"]},
                "pairs": [pair],
                "contacts": [],
                "summary": "Summary.",
                "suggested_message": "",
            },
        )
    run = tmp_path / "output/runs/20261129_daily/run.json"
    save(
        run,
        dict(
            status="completed",
            config=cfg.model_dump(),
            digest_date="2026-11-28",
            discovery_status="completed",
            discovery_window={"start": str(start), "end": "2026-11-28"},
            usage=[],
        ),
    )
    save(
        tmp_path / "state/group-library/topics.approved.json",
        {"approved": True, "topics": [{"name": "X-ray Lags"}, {"name": "AGN SEDs"}]},
    )
    for direction in ("agn-seds", "x-ray-lags"):
        save(
            tmp_path / "index/directions" / direction / "status.json",
            {"direction": direction, "status": "ready"},
        )
    folder = build_weekly(tmp_path, cfg, start, end)
    assert isinstance(folder, Path)
    summary = json.loads((folder / "run.json").read_text())
    assert summary["missing_dates"] == ["2026-11-29"]
    assert summary["discovered"] == 1
    picks = json.loads((folder / "selections.json").read_text())
    assert [p["id"] for p in picks["LRD"]] == ["1234.00001v2"]
    for filename in ("report.html", "email.html"):
        html = (folder / filename).read_text()
        assert html.index("X-ray Lags") < html.index("AGN SEDs")
    message = build_message("a@example.com", ["a@example.com"], folder)
    assert "[INCOMPLETE]" in message["Subject"] and "Weekly arXiv" in message["Subject"]
    assert next(message.iter_attachments()).get_content_type() == "text/html"
