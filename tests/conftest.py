"""Offline fixtures for orchestration tests; real hierarchy logic has separate tests."""

import pytest


def sync_result(cards):
    directions = {c.get("topic", "test") for c in cards}
    snapshots = {
        d: {
            "version": "fixture-" + d,
            "coverage": {c["paper_id"]: ["leaf"] for c in cards if c.get("topic", "test") == d},
        }
        for d in directions
    }
    return (
        cards,
        snapshots,
        {d: {"status": "ready", "papers": len(s["coverage"])} for d, s in snapshots.items()},
    )


@pytest.fixture
def offline_routing(monkeypatch):
    monkeypatch.setattr(
        "cite_my_paper.workflow.route",
        lambda llm, p, snapshots: {
            "directions": {d: list(s["coverage"]) for d, s in snapshots.items()},
            "decisions": [],
            "snapshots": {d: s["version"] for d, s in snapshots.items()},
        },
    )
