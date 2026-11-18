from conftest import sync_result

import json
import threading
from datetime import date
from unittest.mock import Mock

import pytest

from pydantic import BaseModel

from cite_my_paper.arxiv import expand_categories, matches_categories
from cite_my_paper.core import Config, LLM, RetrievalConfig, digest, save
from cite_my_paper.retrieval import RetrievalIndex, compact_card
from cite_my_paper.science import analysis_body, build_library


pytestmark = pytest.mark.usefixtures("offline_routing")


def card(ident, topic="AGN", text="warm corona soft excess accretion"):
    return {
        "paper_id": ident,
        "title": text,
        "topic": topic,
        "doi": "10.x/" + ident,
        "card": {
            "summary": text,
            "contributions": [text],
            "methods": ["spectroscopy"],
            "keywords": text.split(),
            "relevant_scenarios": [text],
            "evidence": [],
        },
    }


def test_large_library_keeps_prompt_bounded_and_routes_real_contribution():
    cards = [
        card(f"p{i:04}", f"topic{i % 20}", f"planet atmosphere transit chemistry object{i}")
        for i in range(1000)
    ]
    cards.append(card("our-corona", "accretion-disk"))
    index = RetrievalIndex(cards, RetrievalConfig())
    papers = [
        {
            "id": str(i),
            "title": "AGN warm corona soft excess",
            "abstract": "Accretion and ultraviolet spectra",
        }
        for i in range(30)
    ]
    route = index.select(papers[0])
    assert "our-corona" in route["candidate_ids"]
    assert len(route["candidate_ids"]) == 1001
    batches = list(index.batches(papers, 16))
    assert sum(len(cs) for _, cs, _ in batches) == 30 * 1001
    for ps, cs, _ in batches:
        assert len(cs) <= 6 and len(ps) == 1
        assert not any("authors" in p or "ids" in p for p in ps)
        assert all(len(json.dumps(compact_card(c), ensure_ascii=False)) <= 1200 for c in cs)


def test_unmatched_abstract_not_silently_dropped():
    index = RetrievalIndex([card("a"), card("b", "LRD", "little red dots galaxies")], RetrievalConfig())
    route = index.select(
        {"id": "x", "title": "Unseen vocabulary", "abstract": "Entirely unfamiliar terminology"}
    )
    assert route["fallback"]
    assert route["candidate_ids"]
    assert (
        len(list(index.batches([{"id": "x", "title": "Unseen vocabulary", "abstract": "Unknown"}], 16))) == 1
    )


def test_category_aliases_crosslists_and_invalid_names():
    assert expand_categories(["galaxies", "high-energy", "cosmology", "astro-ph.GA"]) == [
        "astro-ph.CO",
        "astro-ph.GA",
        "astro-ph.HE",
    ]
    assert matches_categories({"categories": ["astro-ph.SR", "astro-ph.HE"]}, ["astro-ph.HE"])
    assert not matches_categories({"categories": ["astro-ph.SR"]}, ["astro-ph.GA"])
    with pytest.raises(ValueError):
        expand_categories(["astro-ph.Galaxies"])


def test_references_kept_for_citation_but_not_sent_to_scientific_analysis():
    full = {
        "url": "https://arxiv.org/html/x",
        "text": "Original authors, body and enormous references",
        "sections": [
            {"title": "Results", "anchor": "S1", "kind": "body", "text": "Critical scientific finding"},
            {"title": "References", "anchor": "bib", "kind": "references", "text": "LONG_REFERENCE_LIST"},
        ],
    }
    text = analysis_body(full, {"title": "A new study", "abstract": "Abstract"})
    assert "Critical scientific finding" in text and "LONG_REFERENCE_LIST" not in text
    assert full["sections"][1]["text"] == "LONG_REFERENCE_LIST"


def test_schema_retry_repairs_small_output_not_full_paper(tmp_path, monkeypatch):
    class Answer(BaseModel):
        value: int

    monkeypatch.setenv("USTC_LLM_API_KEY", "fake-test-key")
    net = Mock()
    net.request.side_effect = [
        Mock(
            json=lambda: {
                "choices": [{"message": {"content": '{"value":"wrong"}'}, "finish_reason": "stop"}],
                "usage": {},
            }
        ),
        Mock(
            json=lambda: {
                "choices": [{"message": {"content": '{"value":3}'}, "finish_reason": "stop"}],
                "usage": {},
            }
        ),
    ]
    llm = LLM(Config(), tmp_path, net)
    assert llm.ask("Analyze", {"full_text": "ORIGINAL_PAPER_SENTINEL" * 1000}, Answer).value == 3
    second = net.request.call_args_list[1].kwargs["json"]["messages"]
    assert "ORIGINAL_PAPER_SENTINEL" not in json.dumps(second)
    assert "invalid_output" in second[1]["content"]


def test_rate_limiter_counts_requests_in_shared_window(tmp_path, monkeypatch):
    import cite_my_paper.core as core

    clock = [100.0]
    monkeypatch.setattr(core.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(core.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    llm = LLM(Config(llm={"requests_per_minute": 2}), tmp_path, Mock())
    llm._throttle()
    llm._throttle()
    llm._throttle()
    assert clock[0] >= 160.0 and len(llm._requests) <= 2


def test_unchanged_english_card_skips_model_generation(tmp_path):
    source = tmp_path / "library" / "AGN" / "paper"
    source.mkdir(parents=True)
    (source / "paper.md").write_text("Original scientific paper")
    record = card("paper")
    record.update(hash=digest("Original scientific paper"), model="test-model", language="en")
    save(tmp_path / "index/cards/paper.json", record)
    llm = Mock()
    llm.fresh = False
    llm.resolve.return_value = "test-model"
    llm.model = "test-model"
    llm.usage = []
    cards = build_library(tmp_path, Config(), llm)
    assert len(cards) == 1
    llm.ask.assert_not_called()


def test_parallel_analysis_but_arxiv_fetch_stays_on_main_thread(tmp_path, monkeypatch):
    import cite_my_paper.pipeline as pipeline

    cfg = Config(email={"enabled": False}, llm={"workers": 3})
    papers = [
        {
            "id": f"2501.0000{i}v1",
            "base_id": f"2501.0000{i}",
            "title": "warm corona",
            "abstract": "soft excess",
            "published": "2025-01-01",
            "updated": "2025-01-01",
            "url": "https://arxiv.org/abs/x",
        }
        for i in range(3)
    ]
    c = card("ours")
    monkeypatch.setattr(pipeline, "sync_library", lambda *a: sync_result([c]))
    monkeypatch.setattr(pipeline, "discover", lambda *a: papers)
    monkeypatch.setattr(pipeline.LLM, "resolve", lambda s: "test-model")
    monkeypatch.setattr(
        "cite_my_paper.workflow.screen",
        lambda llm, ps, cs: {
            p["id"]: {
                "id": p["id"],
                "matches": [
                    {
                        "paper_id": "ours",
                        "connection_type": "direct_science",
                        "relevance": 3,
                        "contact_value": 0,
                        "reason": "Link",
                        "uncertain": False,
                    }
                ],
            }
            for p in ps
        },
    )
    fetch_threads = []

    def fetch(*args):
        fetch_threads.append(threading.current_thread().name)
        return {"text": "Scientific body", "contacts": [], "sections": []}

    monkeypatch.setattr(pipeline, "fulltext", fetch)
    barrier = threading.Barrier(3)

    def analyze(self, paper, full, cards, screening):
        barrier.wait(timeout=3)
        return {
            "paper": paper,
            "level": "fulltext",
            "directions": screening["routing"]["directions"],
            "contacts": [],
            "summary": "Complete",
            "pairs": [],
            "suggested_message": "",
            "coverage": {},
        }

    monkeypatch.setattr(pipeline.Work, "review", analyze)
    folder = pipeline.execute(tmp_path, cfg, start=date(2025, 1, 1), end=date(2025, 1, 1))
    run = json.loads((folder / "run.json").read_text())
    assert run["fulltext"] == 3 and run["errors"] == 0
    assert fetch_threads == [threading.current_thread().name] * 3


def test_category_change_uses_its_own_discovery_watermark(tmp_path):
    from cite_my_paper.core import Store
    from cite_my_paper.pipeline import date_range
    from datetime import datetime, timezone, timedelta

    store = Store(tmp_path)
    store.set("discovery_scope", digest(expand_categories(["astro-ph.HE"])))
    store.set("discovered_until", "2025-01-01")
    cfg = Config(arxiv={"categories": ["astro-ph.CO"]})
    start, end = date_range(None, None, True, store, cfg)
    assert end == datetime.now(timezone.utc).date() - timedelta(days=1)
    assert start == end - timedelta(days=6)


def test_model_transport_failure_not_reposted_automatically(tmp_path, monkeypatch):
    import httpx
    from cite_my_paper.core import Network

    net = Network(tmp_path)
    request = Mock(side_effect=httpx.ReadTimeout("slow service"))
    monkeypatch.setattr(net.client, "request", request)
    with pytest.raises(RuntimeError):
        net.request("POST", "https://example.org/v1/chat/completions", max_attempts=1)
    assert request.call_count == 1


def test_total_model_deadline_cancels_slow_response(tmp_path, monkeypatch):
    import asyncio
    import httpx
    from cite_my_paper.core import Network

    class SlowClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def request(self, *args, **kwargs):
            await asyncio.sleep(5)
            return httpx.Response(200)

    monkeypatch.setattr(httpx, "AsyncClient", SlowClient)
    with pytest.raises(RuntimeError):
        Network(tmp_path).request(
            "POST", "https://example.org/model", direct=True, total_timeout=0.01, max_attempts=1
        )


@pytest.mark.parametrize("sent", [True, False])
def test_library_change_does_not_reanalyze_completed_old_history(tmp_path, monkeypatch, sent):
    import cite_my_paper.pipeline as pipeline
    from cite_my_paper.core import Store
    from cite_my_paper.reporting import signature

    c = card("ours")
    p = {
        "id": "2001.00001v1",
        "base_id": "2001.00001",
        "title": "Old study",
        "abstract": "Old",
        "published": "2020-01-01",
        "updated": "2020-01-01",
        "categories": ["astro-ph.GA"],
        "url": "https://arxiv.org/abs/2001.00001v1",
    }
    pair = {
        "paper_id": "ours",
        "connection_type": "direct_science",
        "relevance": 3,
        "contact_value": 1,
        "reason": "Scientific link",
        "citation_scenario": "Comparison",
        "evidence": [],
        "limitations": [],
        "citation": {"status": "not_found"},
    }
    analysis = {
        "paper": p,
        "level": "fulltext",
        "summary": "Old result",
        "pairs": [pair],
        "contacts": [],
        "suggested_message": "Existing draft",
    }
    store = Store(tmp_path)
    store.upsert(p)
    store.update(
        p["id"],
        context="old-library",
        screened={"id": p["id"], "matches": [pair]},
        analysis=analysis,
        notified=signature(analysis) if sent else None,
    )
    monkeypatch.setattr(pipeline, "sync_library", lambda *a: sync_result([c]))
    monkeypatch.setattr(pipeline, "discover", lambda *a: [])
    monkeypatch.setattr(pipeline.LLM, "resolve", lambda s: "test-model")
    screening = Mock()
    reading = Mock()
    monkeypatch.setattr("cite_my_paper.workflow.screen", screening)
    monkeypatch.setattr(pipeline.Work, "review", reading)
    pipeline.execute(tmp_path, Config(email={"enabled": False}), daily=True)
    screening.assert_not_called()
    reading.assert_not_called()
    assert Store(tmp_path).rows()[0]["context"] == "old-library"


def test_truncated_model_output_is_not_repaired_as_complete_evidence(tmp_path, monkeypatch):
    from cite_my_paper.science import CapsuleNotes

    monkeypatch.setenv("USTC_LLM_API_KEY", "fake-test-key")
    net = Mock()
    net.request.return_value = Mock(
        json=lambda: {
            "choices": [{"message": {"content": '{"findings":["incomplete'}, "finish_reason": "length"}],
            "usage": {"completion_tokens": 4000},
        }
    )
    llm = LLM(Config(), tmp_path, net)
    with pytest.raises(RuntimeError, match="truncated"):
        llm.ask("Extract capsule", {"text": "scientific content"}, CapsuleNotes)
    assert net.request.call_count == 1
    assert net.request.call_args.kwargs["json"]["max_tokens"] == 4000
