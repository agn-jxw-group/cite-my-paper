from datetime import date
from unittest.mock import Mock

import pytest

from cite_my_paper.core import Config
from cite_my_paper.discovery_retry import discover_with_retry


def test_deferred_retry_keeps_original_window(tmp_path, monkeypatch):
    sleeps = []
    monkeypatch.setattr("cite_my_paper.discovery_retry.time.sleep", sleeps.append)
    discover = Mock(side_effect=[RuntimeError("HTTP 429"), []])
    start, end = date(2026, 11, 19), date(2026, 11, 22)
    assert discover_with_retry(tmp_path, Config(), None, start, end, discover) == []
    assert sleeps == [1800]
    assert discover.call_args_list[0] == discover.call_args_list[1]


def test_failed_revision_scan_reuses_completed_submission_page(tmp_path, monkeypatch):
    import cite_my_paper.arxiv as arxiv

    paper = {"id": "2611.00001v1", "published": "2026-11-19T00:00:00Z", "updated": "2026-11-19T00:00:00Z"}
    monkeypatch.setattr(arxiv, "parse_atom", lambda text: ([paper], 1))
    net = Mock()
    net.request.side_effect = [Mock(text="ok"), RuntimeError("HTTP 429")]
    day = date(2026, 11, 19)
    with pytest.raises(RuntimeError):
        arxiv.discover(tmp_path, Config(), net, day, day)
    net.request.reset_mock(side_effect=True)
    net.request.return_value = Mock(text="ok")
    assert arxiv.discover(tmp_path, Config(), net, day, day) == [paper]
    assert net.request.call_count == 1
    assert "submittedDate" not in net.request.call_args.kwargs["params"]["search_query"]
