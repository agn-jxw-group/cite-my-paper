from unittest.mock import Mock

import pytest

from cite_my_paper.core import Config
from cite_my_paper.references import author_year, sync_references, ReferenceLabels


def authored(ident, title):
    return {
        "paper_id": ident,
        "title": title,
        "authors": ["Chen, Shi-Jiang"],
        "year": 2025,
        "card": {"summary": title, "contributions": [title]},
    }


def test_api_descriptions_make_same_year_references_distinct_and_cache_incrementally(tmp_path):
    cards = [authored("first", "Spectral profiles"), authored("second", "Broadband correlations")]
    llm = Mock(fresh=False, model="test-model")
    llm.resolve.return_value = "test-model"
    llm.ask.return_value = ReferenceLabels(
        papers=[
            {"id": "P0", "description": "Soft excess spectral profiles"},
            {"id": "P1", "description": "Soft excess broadband correlations"},
        ]
    )
    refs = sync_references(tmp_path, Config(), llm, cards)
    assert refs["first"]["reference"] == "Chen+2025 (Soft excess spectral profiles)"
    assert refs["second"]["reference"] == "Chen+2025 (Soft excess broadband correlations)"
    assert refs["first"]["provider"] == "USTC API"
    sync_references(tmp_path, Config(), llm, cards)
    assert llm.ask.call_count == 1
    cards[1]["card"]["summary"] = "A revised contribution"
    llm.ask.return_value = ReferenceLabels(
        papers=[{"id": "P0", "description": "Revised broadband correlations"}]
    )
    sync_references(tmp_path, Config(), llm, cards)
    assert llm.ask.call_count == 2
    assert len(llm.ask.call_args.args[1]["papers"]) == 1


def test_unknown_ids_do_not_activate_reference_registry(tmp_path):
    llm = Mock(fresh=False, model="test-model")
    llm.resolve.return_value = "test-model"
    llm.ask.return_value = ReferenceLabels(papers=[{"id": "unknown", "description": "Soft excess profiles"}])
    with pytest.raises(RuntimeError, match="omitted or duplicated"):
        sync_references(tmp_path, Config(), llm, [authored("first", "Spectral profiles")])
    assert not (tmp_path / "index/references.json").exists()
    assert author_year({"paper_id": "Chen-2026-LLRD", "authors": []}) == "Chen+2026"


def test_topic_only_label_sync_preserves_other_direction_references(tmp_path):
    cards = [authored("first", "Spectral profiles"), authored("second", "Broadband correlations")]
    llm = Mock(fresh=False, model="test-model")
    llm.resolve.return_value = "test-model"
    llm.ask.return_value = ReferenceLabels(
        papers=[
            {"id": "P0", "description": "Soft excess profiles"},
            {"id": "P1", "description": "Broadband correlations"},
        ]
    )
    sync_references(tmp_path, Config(), llm, cards)
    refs = sync_references(tmp_path, Config(), llm, cards[:1], prune=False)
    assert set(refs) == {"first", "second"} and llm.ask.call_count == 1
