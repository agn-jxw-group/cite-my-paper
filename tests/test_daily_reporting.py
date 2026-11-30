from datetime import date
import json
from unittest.mock import Mock

from cite_my_paper.core import Config, Network
from cite_my_paper.reporting import report, build_message, digest_rows
from cite_my_paper.usage import read_usage


def paper(day):
    return {
        "paper": {
            "id": day,
            "title": "New paper",
            "url": "https://arxiv.org/abs/x",
            "published": day,
            "updated": day,
        },
        "level": "fulltext",
        "summary": "Saved analysis",
        "directions": {"LRD": ["ours"]},
        "pairs": [
            {
                "paper_id": "ours",
                "relevance": 4,
                "contact_value": 3,
                "uncertain": False,
                "connection_type": "direct_science",
                "reason": "Specific physical connection.",
                "citation_scenario": "Compare results",
                "citation": {"status": "not_found"},
                "evidence": [],
                "limitations": [],
            }
        ],
        "contacts": [],
        "suggested_message": "",
    }


def run_meta():
    return dict(
        start="2026-11-18",
        end="2026-11-18",
        digest_date="2026-11-18",
        daily=True,
        created="",
        discovered=2,
        queued=2,
        fulltext=2,
        pending=0,
        errors=0,
        discovery_status="completed",
        discovery_window={"start": "2026-11-15", "end": "2026-11-18"},
    )


def test_daily_recommendations_only_cover_digest_date_with_catchup_in_attachment(tmp_path):
    run = run_meta()
    old = paper("2026-11-17")
    new = paper("2026-11-18")
    assert digest_rows([old, new], run) == [new]
    report(tmp_path, run, [old, new], Config())
    selection = json.loads((tmp_path / "selections.json").read_text())
    assert [r["id"] for r in selection["LRD"]] == ["2026-11-18"]
    assert "Earlier-date catch-up results" in (tmp_path / "report.html").read_text()
    name = json.loads((tmp_path / "report-artifacts.json").read_text())["attachment_filename"]
    assert "2026-11-18" in name and (tmp_path / name).exists()
    assert (
        next(build_message("a@example.org", ["a@example.org"], tmp_path).iter_attachments()).get_filename()
        == name
    )


def test_discovery_failure_never_claims_no_strong_matches(tmp_path):
    run = run_meta()
    run.update(discovery_status="failed", discovery_error="HTTP 429 from export.arxiv.org")
    report(tmp_path, run, [paper("2026-11-18")], Config())
    body = (tmp_path / "email.html").read_text()
    assert "Discovery failed" in body and "HTTP 429" in body
    assert "No strong matches today" not in body
    assert not json.loads((tmp_path / "selections.json").read_text())["LRD"]
    (tmp_path / "run.json").write_text(json.dumps(run))
    assert build_message("a@example.org", ["a@example.org"], tmp_path)["Subject"].startswith("[INCOMPLETE]")


def test_usage_uses_local_billing_date_and_preserves_repair_usage(tmp_path):
    (tmp_path / "state").mkdir()
    rows = [
        {
            "at": "2026-11-18T16:01:00+00:00",
            "purpose": "Route abstract",
            "usage": {
                "prompt_tokens": 10,
                "completion_tokens": 2,
                "total_tokens": 12,
                "completion_tokens_details": {"reasoning_tokens": 1},
            },
        },
        {"at": "2026-11-18T15:59:00+00:00", "purpose": "Route abstract", "usage": {"total_tokens": 5}},
    ]
    (tmp_path / "state/usage.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    r = read_usage(tmp_path, date(2026, 11, 19), date(2026, 11, 19))
    assert r["total_tokens"] == 12 and r["reasoning_tokens"] == 1 and r["responses"] == 1


def test_arxiv_429_honors_retry_after_without_sixty_second_cap(tmp_path, monkeypatch):
    import httpx
    import cite_my_paper.core as core

    sleeps = []
    monkeypatch.setattr(core.time, "sleep", lambda n: sleeps.append(n))
    net = Network(tmp_path, arxiv_use_proxy=True)
    net.client.request = Mock(
        side_effect=[
            httpx.Response(
                429,
                headers={"Retry-After": "120"},
                request=httpx.Request("GET", "https://export.arxiv.org/api/query"),
            ),
            httpx.Response(200, request=httpx.Request("GET", "https://export.arxiv.org/api/query")),
        ]
    )
    import pytest

    with pytest.raises(RuntimeError, match="429"):
        net.request("GET", "https://export.arxiv.org/api/query", arxiv=True)
    assert net.client.request.call_count == 1
    with pytest.raises(RuntimeError, match="cooldown"):
        net.request("GET", "https://export.arxiv.org/api/query", arxiv=True)
    assert net.client.request.call_count == 1
    assert (tmp_path / "state/arxiv-requests.jsonl").exists()


def test_arxiv_proxy_switch_is_independent_of_llm(tmp_path, monkeypatch):
    import httpx
    import cite_my_paper.core as core

    original = httpx.Client
    routes = []

    def client(**kwargs):
        routes.append(kwargs.get("trust_env", True))
        return original(
            **kwargs, transport=httpx.MockTransport(lambda request: httpx.Response(200, request=request))
        )

    monkeypatch.setattr(core.httpx, "Client", client)
    net = Network(tmp_path)
    net.request("GET", "https://export.arxiv.org/api/query", arxiv=True)
    assert routes[-1] is False
    net = Network(tmp_path, arxiv_use_proxy=True)
    net.request("GET", "https://export.arxiv.org/api/query", arxiv=True)
    assert routes[-1] is True
    assert Config().arxiv.use_proxy is False


def test_email_distinguishes_incomplete_review_from_earlier_backlog(tmp_path):
    for digest_pending, backlog_pending, subject_tag, text in [
        (2, 0, "INCOMPLETE", "Review incomplete for this digest"),
        (0, 2, "BACKLOG", "Earlier-date backlog"),
    ]:
        run = run_meta()
        run.update(
            digest_pending=digest_pending,
            backlog_pending=backlog_pending,
            pending=2,
            digest_discovered=1 if digest_pending else 0,
            directions={"LRD": {"status": "ready"}},
            direction_pending={"LRD": 2},
        )
        (tmp_path / "run.json").write_text(json.dumps(run))
        report(tmp_path, run, [], Config())
        message = build_message("a@example.org", ["a@example.org"], tmp_path)
        assert message["Subject"].startswith(f"[{subject_tag}]")
        for name in ("email.html", "email.txt", "report.html"):
            body = (tmp_path / name).read_text()
            assert text in body
            assert "No strong matches" not in body


def test_rechecked_strong_connection_can_be_reading_interest(tmp_path):
    row = paper("2026-11-18")
    pair = row["pairs"][0]
    pair.update(uncertain=True, needs_source_check=True, source_check_limited=True)
    pair["limitations"] = ["Sample overlap is not established for the other objects."]
    report(tmp_path, run_meta(), [row], Config())
    selections = json.loads((tmp_path / "selections.json").read_text())
    assert selections["LRD"][0]["label"] == "Reading interest · evidence limited"
    assert "Reading interest · evidence limited" in (tmp_path / "email.html").read_text()
    assert pair["limitations"][0] in (tmp_path / "report.html").read_text()

    from cite_my_paper.policy import contact_pair

    assert not contact_pair(pair, Config())


def test_single_topic_paper_does_not_leak_into_other_topic(tmp_path):
    run = run_meta()
    run["direction_pending"] = {}
    run["directions"] = {"LRD": {"status": "ready"}, "accretion-disk": {"status": "ready"}}
    row = paper("2026-11-18")
    row["coverage"] = {"complete": True, "per_direction": {"LRD": {"complete": True}}}
    row["pairs"][0].update(uncertain=True, needs_source_check=True, source_check_limited=True)
    other = paper("2026-11-18")
    other["paper"].update(id="other")
    other["directions"] = {"accretion-disk": ["ours"]}
    other["pairs"][0]["relevance"] = 1
    report(tmp_path, run, [row, other], Config())
    sections = json.loads((tmp_path / "email-summary.json").read_text())["sections"]
    assert {s["direction"]: len(s["items"]) for s in sections} == {"LRD": 1, "accretion-disk": 0}
