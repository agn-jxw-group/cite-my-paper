import json

import pytest
from datetime import date
from unittest.mock import Mock


from cite_my_paper.core import Config
from cite_my_paper.hierarchy import build_direction, identity, route, sync_library
from cite_my_paper.reporting import direction_selections, rank_key, report
from cite_my_paper.workflow import Work, fair_order


def card(i, direction="AGN"):
    return {
        "paper_id": str(i),
        "title": "Warm corona " + str(i),
        "topic": direction,
        "directions": [direction],
        "doi": "",
        "card": {
            "summary": "Accretion disk soft excess",
            "contributions": ["Measured warm corona"],
            "methods": ["spectroscopy"],
            "keywords": ["AGN"],
            "relevant_scenarios": ["Accretion physics"],
            "evidence": [],
        },
    }


def paper(i="incoming"):
    return {
        "id": str(i),
        "title": "Warm corona",
        "abstract": "Soft excess",
        "url": "https://arxiv.org/abs/x",
        "published": "2025-01-01",
        "updated": "2025-01-01",
    }


def pair(i, **kwargs):
    return dict(
        paper_id=str(i),
        connection_type="direct_science",
        relevance=3,
        contact_value=2,
        reason="Scientific comparison",
        uncertain=False,
        citation_scenario="Compare results",
        relationship="comparison",
        evidence=[],
        limitations=[],
        **kwargs,
    )


class FakeLLM:
    def __init__(self, cfg=None):
        self.cfg = cfg or Config()
        self.model, self.fresh, self.usage = "test-model", False, []
        self.calls = []
        self.omit = False
        self.fail_summary = False
        self.fail_card = False
        self.routing_state = "uncertain"

    def resolve(self):
        return self.model

    def ask(self, purpose, payload, schema):
        self.calls.append((schema.__name__, payload))
        name = schema.__name__
        if name == "Groups":
            result = {
                "groups": [{"name": "Corona physics", "paper_ids": [c["paper_id"] for c in payload["cards"]]}]
            }
        elif name == "Summary":
            if self.fail_summary:
                raise RuntimeError("summary service unavailable")
            ids = (
                [c["paper_id"] for c in payload["cards"]]
                if "cards" in payload
                else sorted({i for c in payload["children"] for i in c["source_ids"]})
            )
            result = {
                "summary": "Accretion physics",
                "keywords": ["AGN"],
                "contributions": [{"text": "Warm corona observations", "source_ids": ids}],
            }
        elif name == "Card":
            if self.fail_card:
                raise RuntimeError("card failure")
            result = card("x")["card"]
            result["summary"] += " " + payload.get("full_text", "")
        elif name == "ReferenceLabels":
            result = {
                "papers": [
                    {"id": p["id"], "description": "Study " + p["title"][:48]} for p in payload["papers"]
                ]
            }
        elif name == "Routing":
            result = {
                "decisions": [
                    {"id": c["id"], "status": self.routing_state, "reason": "Physical connection"}
                    for c in payload["summaries"]
                ]
            }
        elif name == "Screening":
            result = {
                "papers": [
                    {"id": p["id"], "matches": [pair(i) for i in p["candidate_ids"]]}
                    for p in payload["new_papers"]
                ]
            }
            if self.omit:
                result["papers"][0]["matches"].pop()
                self.omit = False
        elif name == "CapsuleNotes":
            result = {"findings": ["A warm corona result"], "evidence": [], "limitations": []}
        elif name == "Analysis":
            result = {
                "summary": "Connection",
                "pairs": [pair(c["paper_id"]) for c in payload["authored_cards"]],
                "suggested_message": "",
            }
            if self.omit:
                result["pairs"].pop()
                self.omit = False
        else:
            raise AssertionError(name)
        return schema.model_validate(result)


def tree(tmp_path, count=20, llm=None):
    llm = llm or FakeLLM()
    cards = [card(i) for i in range(count)]
    result = build_direction(tmp_path, llm.cfg, llm, "AGN", cards)
    result["version"] = "v1"
    return llm, cards, result


def test_twenty_cards_all_checked_including_bm25_last(tmp_path):
    llm, cards, snapshot = tree(tmp_path)
    cards[-1]["title"] = "Unseen vocabulary"
    work = Work(tmp_path, llm)
    result = work.screening(paper(), cards, {"AGN": snapshot})
    assert result["complete"]
    assert set(result["checked_ids"]) == {str(i) for i in range(20)}
    assert len(result["matches"]) == 20
    assert len([s for s, _ in llm.calls if s == "Screening"]) == 4
    assert max(len(p["authored_cards"]) for s, p in llm.calls if s == "Screening") <= 6


def test_missing_card_id_retried_without_repeating_complete_batches(tmp_path):
    llm, cards, snapshot = tree(tmp_path)
    llm.omit = True
    work = Work(tmp_path, llm)
    result = work.screening(paper(), cards, {"AGN": snapshot})
    assert result["complete"]
    assert [len(p["authored_cards"]) for s, p in llm.calls if s == "Screening"] == [6, 1, 6, 6, 2]
    before = len(llm.calls)
    result = work.screening(paper(), cards, {"AGN": snapshot})
    assert result["complete"] and len(llm.calls) == before
    assert any(
        json.loads(p.read_text())["status"] == "complete" for p in (tmp_path / "state/work").glob("*.json")
    )


def test_capsule_once_per_incoming_and_comparison_resume(tmp_path):
    llm, cards, snapshot = tree(tmp_path)
    work = Work(tmp_path, llm)
    screened = work.screening(paper(), cards, {"AGN": snapshot})
    full = {
        "text": "FULL_BODY_SENTINEL scientific content",
        "contacts": [],
        "sections": [],
        "references_available": False,
    }
    llm.omit = True
    partial = work.review(paper(), full, cards, screened)
    assert partial["level"] == "fulltext"
    assert [len(p["authored_cards"]) for s, p in llm.calls if s == "Analysis"] == [6, 1, 6, 6, 2]
    before = len(llm.calls)
    result = work.review(paper(), full, cards, screened)
    assert result["level"] == "fulltext" and len(result["pairs"]) == 20
    assert len(llm.calls) == before
    assert sum(s == "CapsuleNotes" for s, _ in llm.calls) == 1
    assert all("FULL_BODY_SENTINEL" not in json.dumps(p) for s, p in llm.calls if s == "Analysis")
    assert all(p["citation"]["status"] == "unknown" for p in result["pairs"])


def test_source_coverage_bounded_nodes_and_affected_leaf_only(tmp_path):
    llm, cards, original = tree(tmp_path, 113)
    assert len(original["coverage"]) == 113
    assert all(original["coverage"].values())
    assert all(len(n["source_ids"]) <= 12 for n in original["leaves"])
    assert all(len(n["children"]) <= 8 for n in original["nodes"].values())
    before = len(llm.calls)
    cards[0]["card"]["summary"] = "A revised observation"
    updated = build_direction(tmp_path, llm.cfg, llm, "AGN", cards, original)
    new_calls = llm.calls[before:]
    assert all(s == "Summary" for s, _ in new_calls)
    assert 1 <= len(new_calls) <= 3  # unchanged summaries can reuse ancestor content
    assert len(updated["coverage"]) == 113


def test_unassigned_ids_go_to_other_contributions(tmp_path):
    llm = FakeLLM()
    original = llm.ask

    def ask(purpose, payload, schema):
        if schema.__name__ == "Groups":
            return schema(groups=[])
        return original(purpose, payload, schema)

    llm.ask = ask
    _, _, result = tree(tmp_path, 20, llm)
    assert all(n["unclassified"] for n in result["leaves"])
    assert all(result["coverage"].values())


def add_source(root, group, ident, directions=None):
    folder = root / "library" / group / ident
    folder.mkdir(parents=True)
    (folder / "paper.md").write_text("Scientific content " + ident)
    (folder / "meta.json").write_text(json.dumps({"title": ident, "directions": directions or []}))
    return folder


def test_atomic_direction_failure_and_multidirection_membership(tmp_path):
    shared = add_source(tmp_path, "LRD", "shared", ["AGN"])
    add_source(tmp_path, "AGN", "other")
    llm = FakeLLM()
    cards, snapshots, status = sync_library(tmp_path, llm.cfg, llm)
    assert len(cards) == 2 and set(snapshots) == {"LRD", "AGN"}
    assert all("shared" in s["coverage"] for s in snapshots.values())
    pointer = (tmp_path / "index/directions" / identity("LRD") / "active.json").read_text()
    (shared / "paper.md").write_text("Changed scientific content")
    llm.fail_summary = True
    cards, snapshots, status = sync_library(tmp_path, llm.cfg, llm)
    assert not snapshots and all(s["status"] == "paused" for s in status.values())
    assert (tmp_path / "index/directions" / identity("LRD") / "active.json").read_text() == pointer
    llm.fail_summary = False
    _, snapshots, _ = sync_library(tmp_path, llm.cfg, llm)
    assert set(snapshots) == {"LRD", "AGN"}


def test_failed_direction_does_not_stop_unaffected_direction(tmp_path):
    bad = add_source(tmp_path, "LRD", "bad")
    add_source(tmp_path, "AGN", "good")
    llm = FakeLLM()
    sync_library(tmp_path, llm.cfg, llm)
    (bad / "paper.md").write_text("Modified")
    llm.fail_card = True
    _, snapshots, statuses = sync_library(tmp_path, llm.cfg, llm)
    assert set(snapshots) == {"AGN"} and statuses["LRD"]["status"] == "paused"


def test_delete_and_membership_change_sync_without_regenerating_card(tmp_path):
    first = add_source(tmp_path, "AGN", "first")
    second = add_source(tmp_path, "AGN", "second")
    llm = FakeLLM()
    sync_library(tmp_path, llm.cfg, llm)
    before = sum(s == "Card" for s, _ in llm.calls)
    (first / "meta.json").write_text(json.dumps({"directions": ["LRD"]}))
    (second / "paper.md").unlink()
    _, snapshots, status = sync_library(tmp_path, llm.cfg, llm)
    assert set(snapshots) == {"AGN", "LRD"}
    assert all(set(s["coverage"]) == {"first"} for s in snapshots.values())
    assert sum(s == "Card" for s, _ in llm.calls) == before


def test_uncertain_root_expands_every_leaf(tmp_path):
    llm, _, snapshot = tree(tmp_path, 100)
    result = route(llm, paper(), {"AGN": snapshot})
    assert len(result["directions"]["AGN"]) == 100
    assert sum(s == "Routing" for s, _ in llm.calls) == 1


def test_every_root_direction_checked_in_packets(tmp_path):
    llm = FakeLLM()
    snapshots = {}
    for i in range(19):
        s = build_direction(tmp_path, llm.cfg, llm, str(i), [card(i)])
        s["version"] = str(i)
        snapshots[str(i)] = s
    result = route(llm, paper(), snapshots)
    assert len(result["directions"]) == 19
    assert [len(p["summaries"]) for s, p in llm.calls if s == "Routing"] == [8, 8, 3]


def test_per_direction_five_crossdirection_shared_details_and_relevance_first(tmp_path):
    rows = []
    for i in range(12):
        d = "LRD" if i < 6 else "AGN"
        rows.append(
            {
                "paper": paper(i),
                "level": "fulltext",
                "summary": "Result",
                "contacts": [],
                "pairs": [{**pair("ours"), "citation": {"status": "not_found"}}],
                "directions": {d: ["ours"]},
                "suggested_message": "",
            }
        )
    shared = {**rows[0], "paper": paper("shared"), "directions": {"LRD": ["ours"], "AGN": ["ours"]}}
    shared["pairs"] = [{**shared["pairs"][0], "relevance": 4}]
    rows.append(shared)
    selected = direction_selections(rows, Config())
    assert len(selected["LRD"]) == len(selected["AGN"]) == 5
    assert all(values[0]["paper"]["id"] == "shared" for values in selected.values())
    strong = {**shared, "pairs": [{**shared["pairs"][0], "contact_value": 0}]}
    assert rank_key(strong) > rank_key(rows[0])
    report(
        tmp_path,
        dict(start="2025-01-01", end="2025-01-01", created="", discovered=13, pending=0, errors=0),
        rows,
        Config(),
    )
    text = (tmp_path / "report.html").read_text()
    assert text.count('id="paper-shared"') == 1
    assert len(json.loads((tmp_path / "selections.json").read_text())["AGN"]) == 5


def test_fair_direction_order_deduplicates():
    items = [({"id": str(i)}, {"routing": {"directions": {"AGN": ["ours"]}}}) for i in range(50)]
    items += [({"id": "LRD"}, {"routing": {"directions": {"LRD": ["ours"], "AGN": ["ours"]}}})]
    result = fair_order(items, ["AGN", "LRD"])
    assert result[1][0]["id"] == "LRD" and len(result) == 51


def test_fulltext_limit_counts_unique_incoming_versions(tmp_path, monkeypatch):
    from cite_my_paper import pipeline
    from conftest import sync_result

    cards = [card("ours", "LRD"), card("other", "AGN")]
    monkeypatch.setattr(pipeline, "sync_library", lambda *a: sync_result(cards))
    monkeypatch.setattr(pipeline.LLM, "resolve", lambda self: "test-model")
    monkeypatch.setattr(pipeline, "discover", lambda *a: [paper(i) for i in range(210)])

    def screening(self, p, cards, snapshots):
        return {
            "id": p["id"],
            "complete": True,
            "retrieved_ids": ["ours", "other"],
            "matches": [pair("ours"), pair("other")],
            "routing": {"directions": {"LRD": ["ours"], "AGN": ["other"]}},
        }

    monkeypatch.setattr(Work, "screening", screening)
    fetch = Mock(side_effect=ValueError("HTML unavailable"))
    monkeypatch.setattr(pipeline, "fulltext", fetch)
    folder = pipeline.execute(
        tmp_path, Config(email={"enabled": False}), start=date(2025, 1, 1), end=date(2025, 1, 1)
    )
    assert fetch.call_count == 200
    run = json.loads((folder / "run.json").read_text())
    assert run["pending"] == 210
    assert run["direction_pending"] == {"LRD": 210, "AGN": 210}


def test_thousand_paper_tree_has_no_source_omissions(tmp_path):
    llm, _, snapshot = tree(tmp_path, 1000)
    assert len(snapshot["coverage"]) == 1000
    assert all(snapshot["coverage"].values())
    assert max(len(n["source_ids"]) for n in snapshot["leaves"]) <= 12
    assert max(len(n["children"]) for n in snapshot["nodes"].values()) <= 8
    # No single grouping prompt is proportional to the entire library.
    assert max(len(p["cards"]) for s, p in llm.calls if s == "Groups") <= 48


def test_missing_direction_decision_is_pending_not_rejected(tmp_path):
    llm, _, snapshot = tree(tmp_path, 1)
    previous = llm.ask

    def ask(purpose, payload, schema):
        if schema.__name__ == "Routing":
            return schema(decisions=[])
        return previous(purpose, payload, schema)

    llm.ask = ask
    with pytest.raises(RuntimeError, match="coverage incomplete"):
        route(llm, paper(), {"AGN": snapshot})


@pytest.mark.parametrize("valid_location", [True, False])
def test_targeted_source_revisit_uses_requested_portion_only(tmp_path, valid_location):
    llm, cards, snapshot = tree(tmp_path, 1)
    work = Work(tmp_path, llm)
    screened = work.screening(paper(), cards, {"AGN": snapshot})
    original = llm.ask
    requests = []

    def ask(purpose, payload, schema):
        if purpose.startswith("Compare the reusable"):
            answer = original(purpose, payload, schema)
            answer.pairs[0].needs_source_check = True
            location = payload["capsule"]["parts"][0]["source_location"] if valid_location else "Section 9"
            answer.pairs[0].source_locations = [location]
            return answer
        if purpose.startswith("Resolve these comparison"):
            requests.append(payload)
            return schema.model_validate(
                {"summary": "Resolved", "pairs": [pair("0")], "suggested_message": ""}
            )
        return original(purpose, payload, schema)

    llm.ask = ask
    full = {
        "text": "TARGETED_SECTION " + "x" * 30000,
        "contacts": [],
        "sections": [],
        "references_available": False,
    }
    result = work.review(paper(), full, cards, screened)
    assert result["level"] == "fulltext"
    if not valid_location:
        assert not requests
        assert result["pairs"][0]["source_check_limited"] is True
        return
    assert len(requests) == 1
    assert len(requests[0]["source_portions"]) == 1
    assert len(requests[0]["source_portions"][0]["text"]) == llm.cfg.llm.chunk_chars


def test_completed_direction_can_recommend_while_other_direction_pending():
    row = {
        "paper": paper(),
        "level": "partial fulltext (comparisons pending)",
        "summary": "Result",
        "pairs": [{**pair("a"), "citation": {"status": "unknown"}}],
        "directions": {"AGN": ["a"], "LRD": ["b"]},
        "coverage": {
            "complete": False,
            "per_direction": {"AGN": {"complete": True}, "LRD": {"complete": False}},
        },
    }
    selection = direction_selections([row], Config())
    assert len(selection["AGN"]) == 1 and not selection["LRD"]


def test_unclassified_leaf_kept_even_when_parent_branch_rejected(tmp_path):
    llm, _, snapshot = tree(tmp_path, 20)
    snapshot["leaves"][0]["unclassified"] = True
    root_id = snapshot["root"]

    def ask(purpose, payload, schema):
        return schema.model_validate(
            {
                "decisions": [
                    dict(id=n["id"], status="match" if n["id"] == root_id else "no", reason="Decision")
                    for n in payload["summaries"]
                ]
            }
        )

    llm.ask = ask
    result = route(llm, paper(), {"AGN": snapshot})
    assert set(result["directions"]["AGN"]) == set(snapshot["leaves"][0]["source_ids"])


def test_direction_override_counts_reading_and_cited_in_same_quota():
    rows = []
    for i in range(10):
        p = {**pair("ours"), "contact_value": 0, "citation": {"status": "cited" if i % 2 else "unknown"}}
        rows.append({"paper": paper(i), "level": "fulltext", "pairs": [p], "directions": {"LRD": ["ours"]}})
    selected = direction_selections(rows, Config(report={"per_direction": {"LRD": 3}}))
    assert len(selected["LRD"]) == 3


def test_fresh_shared_paper_is_read_once_and_unchanged_sync_uses_no_api(tmp_path):
    add_source(tmp_path, "AGN", "shared", ["LRD"])
    llm = FakeLLM()
    llm.fresh = True
    sync_library(tmp_path, llm.cfg, llm)
    assert sum(s == "Card" for s, _ in llm.calls) == 1
    llm.fresh = False
    before = len(llm.calls)
    sync_library(tmp_path, llm.cfg, llm)
    assert len(llm.calls) == before


def test_crossdirection_pipeline_fetches_and_drafts_each_paper_once(tmp_path, monkeypatch):
    from cite_my_paper import pipeline

    llm = FakeLLM(Config(email={"enabled": False}))
    c = card("ours", "AGN")
    c["directions"] = ["AGN", "LRD"]
    snapshots = {
        d: {**build_direction(tmp_path, llm.cfg, llm, d, [c]), "version": "v-" + d} for d in ("AGN", "LRD")
    }
    statuses = {d: {"status": "ready", "papers": 1} for d in snapshots}
    monkeypatch.setattr(pipeline, "LLM", lambda *a, **kw: llm)
    monkeypatch.setattr(pipeline, "sync_library", lambda *a: ([c], snapshots, statuses))
    monkeypatch.setattr(pipeline, "discover", lambda *a: [paper("one"), paper("two")])
    fetch = Mock(
        return_value={
            "text": "Scientific body",
            "contacts": [],
            "sections": [],
            "references_available": False,
        }
    )
    draft = Mock(return_value="Combined English draft")
    monkeypatch.setattr("cite_my_paper.workflow.check_citation", lambda *a: {"status": "not_found"})
    monkeypatch.setattr(pipeline, "fulltext", fetch)
    monkeypatch.setattr(pipeline, "draft_message", draft)
    folder = pipeline.execute(tmp_path, llm.cfg, start=date(2025, 1, 1), end=date(2025, 1, 1))
    assert fetch.call_count == draft.call_count == 2
    selected = json.loads((folder / "selections.json").read_text())
    assert all(len(v) == 2 for v in selected.values())
    run = json.loads((folder / "run.json").read_text())
    assert run["direction_pending"] == {"AGN": 0, "LRD": 0}
    assert len(json.loads((folder / "authored-cards.json").read_text())) == 1


def test_routing_omits_provenance_ids_but_snapshot_keeps_them(tmp_path):
    llm = FakeLLM()
    ident = "A-very-long-authored-paper-directory-identifier"
    c = card(ident)
    c["title"] = "A scientific title"
    snapshot = build_direction(tmp_path, llm.cfg, llm, "AGN", [c])
    snapshot["version"] = "v1"
    route(llm, paper(), {"AGN": snapshot})
    payload = [p for s, p in llm.calls if s == "Routing"][0]
    assert ident not in json.dumps(payload)
    assert ident in snapshot["coverage"]
    summaries = [p for s, p in llm.calls if s == "Summary"]
    assert ident not in json.dumps(summaries)
    assert any(
        ident in c["source_ids"] for n in snapshot["nodes"].values() for c in n["content"]["contributions"]
    )


def test_invalid_direction_quota_is_rejected():
    with pytest.raises(ValueError):
        Config(report={"per_direction": {"LRD": -1}})


def test_corrupt_snapshot_pauses_only_affected_direction(tmp_path):
    add_source(tmp_path, "AGN", "one")
    add_source(tmp_path, "LRD", "two")
    llm = FakeLLM()
    sync_library(tmp_path, llm.cfg, llm)
    (tmp_path / "index/directions" / identity("AGN") / "active.json").write_text("broken JSON")
    _, snapshots, statuses = sync_library(tmp_path, llm.cfg, llm)
    assert set(snapshots) == {"LRD"} and statuses["AGN"]["status"] == "paused"


def test_usage_stage_extraction_mentions_authored_papers_without_becoming_library():
    from cite_my_paper.pipeline import usage_by_stage

    result = usage_by_stage(
        [
            {
                "purpose": "Read this scientific text rather than selecting for authored papers",
                "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
            }
        ]
    )
    assert result["extraction"]["total_tokens"] == 12 and "library" not in result
