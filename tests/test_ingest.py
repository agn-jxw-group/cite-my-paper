import base64
import json

import httpx
import pytest
from typer.testing import CliRunner

from cite_my_paper.cli import app
from cite_my_paper.core import Config
from cite_my_paper.ingest import import_pdf


def mineru(monkeypatch, body):
    original = httpx.Client

    def handle(request):
        assert request.url.path == "/file_parse"
        assert b"application/pdf" in request.content
        return httpx.Response(200, json=body)

    monkeypatch.setattr(
        "cite_my_paper.ingest.httpx.Client",
        lambda **kwargs: original(**kwargs, transport=httpx.MockTransport(handle)),
    )


def test_cli_import_preserves_pdf_markdown_metadata_and_images(tmp_path, monkeypatch):
    pdf = tmp_path / "Example.pdf"
    pdf.write_bytes(b"%PDF-1.4 test")
    mineru(
        monkeypatch,
        {
            "version": "2.7",
            "results": {
                "Example": {
                    "md_content": "# Example paper\n\n![figure](images/a.png)",
                    "images": {"a.png": "data:image/png;base64," + base64.b64encode(b"image").decode()},
                    "content_list": [{"type": "text"}],
                }
            },
        },
    )
    metadata = tmp_path / "metadata.json"
    metadata.write_text(json.dumps({"doi": "10.example/test", "directions": ["accretion-disk"]}))
    result = CliRunner().invoke(
        app,
        [
            "library",
            "ingest",
            str(pdf),
            "--library",
            "LRD",
            "--root",
            str(tmp_path),
            "--metadata",
            str(metadata),
        ],
    )
    assert result.exit_code == 0, result.output
    target = tmp_path / "library/LRD/Example"
    assert (target / "images/a.png").read_bytes() == b"image"
    assert (target / "source.pdf").read_bytes() == pdf.read_bytes()
    assert (target / "paper.md").read_text().startswith("# Example paper")
    assert json.loads((target / "meta.json").read_text())["doi"] == "10.example/test"
    assert json.loads((target / "import.json").read_text())["source_sha256"]
    assert not (tmp_path / "index").exists()  # API card build is opt-in.
    with pytest.raises(ValueError, match="already exists"):
        import_pdf(tmp_path, Config(), pdf, "LRD")


@pytest.mark.parametrize(
    "entry",
    [
        {"md_content": ""},
        {"md_content": "# Paper", "images": {"../../escape.png": "YQ=="}},
        {"md_content": "# Paper", "images": {"a.png": "not base64"}},
    ],
)
def test_failed_conversion_does_not_publish_a_partial_paper(tmp_path, monkeypatch, entry):
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF-test")
    mineru(monkeypatch, {"results": {"paper": entry}})
    with pytest.raises(ValueError):
        import_pdf(tmp_path, Config(), pdf, "LRD")
    assert not (tmp_path / "library/LRD/paper").exists()
    assert not list((tmp_path / "library").glob("*/*/paper.md"))
