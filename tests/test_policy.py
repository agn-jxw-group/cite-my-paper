from copy import deepcopy

from cite_my_paper.core import Config
from cite_my_paper.reporting import direction_selections, recommendation_label
from cite_my_paper.policy import contact_pair, rejection_reasons


def row():
    return {
        "paper": {"id": "new", "updated": "2026-11-17"},
        "level": "fulltext",
        "directions": {"LRD": ["a"], "AGN": ["b"]},
        "pairs": [
            {
                "paper_id": p,
                "relevance": 3,
                "contact_value": 2,
                "uncertain": False,
                "connection_type": "physical_mechanism",
                "citation": {"status": "not_found"},
            }
            for p in ("a", "b")
        ],
    }


def test_no_fill_and_direction_specific_gate():
    r = row()
    r["pairs"][0]["relevance"] = 1
    out = direction_selections([r], Config())
    assert out["LRD"] == [] and out["AGN"] == [r]
    r["pairs"][1]["uncertain"] = True
    assert direction_selections([r], Config()) == {"AGN": [r], "LRD": []}
    assert recommendation_label(r, "AGN") == "Reading interest · evidence limited"
    assert not contact_pair(r["pairs"][1], Config())


def test_unknown_legacy_confidence_and_unfinished_review_not_promoted():
    r = row()
    del r["pairs"][0]["uncertain"]
    assert "legacy_confidence_not_recorded" in rejection_reasons(r["pairs"][0], Config())
    r["coverage"] = {"complete": False}
    assert all(not xs for xs in direction_selections([r], Config()).values())


def test_contact_score_cannot_be_borrowed_from_a_weaker_match():
    r = row()
    r["directions"]["LRD"] = ["a", "b"]
    r["pairs"][0]["contact_value"] = 0
    r["pairs"][1]["relevance"] = 2
    r["pairs"][1]["contact_value"] = 4
    assert recommendation_label(r, "LRD") == "Reading interest"
    assert not any(contact_pair(p, Config()) for p in r["pairs"])
    r["pairs"][0]["contact_value"] = 2
    assert recommendation_label(r, "LRD") == "Contact opportunity"
    r["pairs"][0]["citation"]["status"] = "unknown"
    assert "unverified" in recommendation_label(r, "LRD")


def test_ceiling_and_configurable_thresholds():
    rows = []
    for i in range(9):
        r = deepcopy(row())
        r["paper"]["id"] = str(i)
        rows.append(r)
    assert len(direction_selections(rows, Config())["LRD"]) == 5
    assert not direction_selections(
        rows, Config(report={"min_reading_relevance": 4, "min_main_relevance": 4})
    )["LRD"]
    assert len(direction_selections(rows[:2], Config())["LRD"]) == 2


def test_pending_count_handles_serialized_null_and_rejected_matches():
    import json
    from cite_my_paper.pipeline import pending_for_direction

    r = {
        "analysis": "null",
        "screened": json.dumps(
            {
                "complete": True,
                "routing": {"directions": {"LRD": ["a"]}},
                "matches": [
                    {"paper_id": "a", "connection_type": "unrelated", "relevance": 0, "uncertain": False}
                ],
            }
        ),
    }
    assert not pending_for_direction(r, "LRD")
    r["screened"] = json.dumps(
        {
            "complete": True,
            "routing": {"directions": {"LRD": ["a"]}},
            "matches": [
                {"paper_id": "a", "connection_type": "direct_science", "relevance": 3, "uncertain": False}
            ],
        }
    )
    assert pending_for_direction(r, "LRD")
    r["analysis"] = json.dumps({"level": "fulltext"})
    assert not pending_for_direction(r, "LRD")
