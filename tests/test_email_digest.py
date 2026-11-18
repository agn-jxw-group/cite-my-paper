import json

import pytest

from cite_my_paper.core import Config
from cite_my_paper.reporting import build_message, report


def result(i, direction):
    return {
        "paper": {
            "id": str(i),
            "title": "New research " + str(i),
            "url": "https://arxiv.org/abs/" + str(i),
            "updated": "2026-11-12",
        },
        "level": "fulltext",
        "summary": "LONG_FULL_REPORT_SUMMARY",
        "pairs": [
            {
                "paper_id": direction + "-ours",
                "connection_type": "direct_science",
                "relevance": 3,
                "contact_value": 2,
                "uncertain": False,
                "reason": "Useful comparison. " * 40,
                "citation_scenario": "LONG_CITATION_SCENARIO",
                "citation": {"status": "not_found"},
                "evidence": [{"quote": "FULL_EVIDENCE_ONLY", "location": "Section 4", "verified": True}],
                "limitations": [],
            }
        ],
        "directions": {direction: [direction + "-ours"]},
        "contacts": [{"author": "Author", "email": "paper-author@example.org", "affiliation": "Institute"}],
        "suggested_message": "FULL_DRAFT_ONLY",
    }


def test_mail_digest_has_separate_direction_quotas_and_short_reasons(tmp_path):
    rows = [result(i, "LRD") for i in range(8)] + [result(i + 8, "accretion-disk") for i in range(8)]
    rows[0]["paper"]["title"] = "<script>untrusted()</script>"
    run = dict(
        start="2026-11-10",
        end="2026-11-12",
        created="",
        discovered=16,
        queued=16,
        fulltext=16,
        pending=0,
        errors=0,
    )
    report(tmp_path, run, rows, Config())
    summary = json.loads((tmp_path / "email-summary.json").read_text())
    assert summary["unique_papers"] == 10
    assert {s["direction"]: len(s["items"]) for s in summary["sections"]} == {"LRD": 5, "accretion-disk": 5}
    assert all(len(p["reason"]) <= 181 for s in summary["sections"] for p in s["items"])
    body = (tmp_path / "email.html").read_text()
    assert "FULL_EVIDENCE_ONLY" not in body and "FULL_DRAFT_ONLY" not in body
    assert "paper-author@example.org" not in body and "LONG_FULL_REPORT_SUMMARY" not in body
    assert "<details" not in body and "<style" not in body
    assert len(body) < len((tmp_path / "report.html").read_text())
    assert "<script>untrusted()" not in body


def test_mime_body_is_compact_and_full_report_is_only_an_attachment(tmp_path):
    (tmp_path / "email.html").write_text("<p>COMPACT_HTML</p>")
    (tmp_path / "email.txt").write_text("COMPACT_TEXT")
    (tmp_path / "report.html").write_text("<p>FULL_ATTACHMENT_α</p>")
    msg = build_message("owner@example.org", ["owner@example.org"], tmp_path)
    assert msg.get_content_type() == "multipart/mixed"
    assert "COMPACT_HTML" in msg.get_body(("html",)).get_content()
    assert "FULL_ATTACHMENT" not in msg.get_body(("html",)).get_content()
    assert "COMPACT_TEXT" in msg.get_body(("plain",)).get_content()
    attached = list(msg.iter_attachments())
    assert len(attached) == 1 and attached[0].get_filename() == "cite-my-paper-full-report.html"
    assert "FULL_ATTACHMENT_α" in attached[0].get_content()
    assert msg["To"] == "owner@example.org"


def test_missing_email_digest_never_silently_sends_full_inline_report(tmp_path):
    (tmp_path / "report.html").write_text("LONG_REPORT")
    with pytest.raises(RuntimeError, match="Compact email digest missing"):
        build_message("owner@example.org", ["owner@example.org"], tmp_path)


def test_email_reason_preserves_whole_historical_sentence_instead_of_clipping():
    from cite_my_paper.reporting import email_reason

    first = "A comparison of " + "specialized observations " * 12 + "constrains the same physical mechanism."
    actual = email_reason({"reason": first + " A second sentence is unnecessary."})
    assert actual == first
    assert len(actual) > 180 and "…" not in actual
    assert (
        email_reason({"reason": "Chen et al. provide the comparison. More details follow."})
        == "Chen et al. provide the comparison."
    )
    assert (
        email_reason({"reason": "The observed 0.5–2.0 keV band matters. More details follow."})
        == "The observed 0.5–2.0 keV band matters."
    )


def test_email_reason_prefers_model_written_one_liner_and_rejects_ellipsis():
    from cite_my_paper.reporting import email_reason
    from cite_my_paper.science import PairAnalysis
    from pydantic import ValidationError

    pair = {
        "email_reason": "Our measurements directly test their corona model.",
        "reason": "A much longer scientific explanation. More detail.",
    }
    assert email_reason(pair) == pair["email_reason"]
    record = {
        **result(1, "LRD")["pairs"][0],
        "relationship": "comparison",
        "email_reason": pair["email_reason"],
    }
    assert PairAnalysis.model_validate(record).email_reason == pair["email_reason"]
    with pytest.raises(ValidationError, match="without ellipses"):
        PairAnalysis.model_validate({**record, "email_reason": "Our measurements test their model…"})


def test_digest_names_the_authored_paper_instead_of_both_papers(tmp_path):
    row = result(1, "LRD")
    row["pairs"][0]["reason"] = "Both papers address X-ray weakness. More details follow."
    ref = "Chen+2026 (LLRD X-ray weakness)"
    run = dict(
        start="2026-11-10",
        end="2026-11-12",
        created="",
        discovered=1,
        queued=1,
        fulltext=1,
        pending=0,
        errors=0,
        authored_references={
            "LRD-ours": {"reference": ref, "title": "Our full scientific title", "doi": "10.1234/example"}
        },
    )
    report(tmp_path, run, [row], Config())
    body = (tmp_path / "email.html").read_text()
    from bs4 import BeautifulSoup

    assert "This paper and " + ref in BeautifulSoup(body, "html.parser").get_text()
    assert "Both papers" not in body and "https://doi.org/10.1234/example" in body
    assert ref in (tmp_path / "email.txt").read_text()
    msg = build_message("owner@example.org", ["owner@example.org"], tmp_path)
    assert ref in next(msg.iter_attachments()).get_content()
