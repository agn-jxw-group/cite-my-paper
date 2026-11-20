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


def cloud_archive():
    import io
    import zipfile

    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr("result/full.md", "# Cloud paper\n\n![figure](images/figure.png)")
        archive.writestr("result/images/figure.png", b"cloud-image")
        archive.writestr("result/paper_content_list.json", "[]")
    return stream.getvalue()


def test_cloud_key_upload_poll_and_archive_without_token_on_storage(tmp_path, monkeypatch):
    pdf = tmp_path / "cloud.pdf"
    pdf.write_bytes(b"%PDF-cloud")
    monkeypatch.setenv("MINERU_API_KEY", "fake-mineru-key")
    original = httpx.Client
    states = iter(["running", "done"])

    def handle(request):
        if request.url.host == "mineru.net":
            assert request.headers["Authorization"] == "Bearer fake-mineru-key"
            if request.method == "POST":
                payload = json.loads(request.content)
                assert payload["model_version"] == "vlm"
                assert payload["files"][0]["name"] == "cloud.pdf"
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "data": {"batch_id": "test-batch", "file_urls": ["https://storage.test/upload"]},
                    },
                )
            state = next(states)
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "extract_result": [
                            {
                                "file_name": "cloud.pdf",
                                "state": state,
                                "full_zip_url": "https://storage.test/result",
                            }
                        ]
                    },
                },
            )
        assert "Authorization" not in request.headers
        if request.method == "PUT":
            assert request.content == pdf.read_bytes()
            return httpx.Response(200)
        return httpx.Response(200, content=cloud_archive())

    monkeypatch.setattr(
        "cite_my_paper.mineru_cloud.httpx.Client",
        lambda **kwargs: original(**kwargs, transport=httpx.MockTransport(handle)),
    )
    monkeypatch.setattr("cite_my_paper.mineru_cloud.time.sleep", lambda seconds: None)
    target = import_pdf(tmp_path, Config(), pdf, "LRD")
    assert (target / "images/figure.png").read_bytes() == b"cloud-image"
    assert (target / "mineru-result.zip").exists()
    record = json.loads((target / "import.json").read_text())
    assert record["mode"] == "cloud"
    assert record["batch_id"] == "test-batch"
    assert "fake-mineru-key" not in (target / "import.json").read_text()


def test_cloud_failure_does_not_create_library_entry(tmp_path, monkeypatch):
    pdf = tmp_path / "failed.pdf"
    pdf.write_bytes(b"%PDF-cloud")
    monkeypatch.setenv("MINERU_API_KEY", "fake-mineru-key")
    original = httpx.Client
    monkeypatch.setattr(
        "cite_my_paper.mineru_cloud.httpx.Client",
        lambda **kwargs: original(
            **kwargs, transport=httpx.MockTransport(lambda request: httpx.Response(401))
        ),
    )
    with pytest.raises(RuntimeError, match="HTTPStatusError"):
        import_pdf(tmp_path, Config(), pdf, "LRD")
    assert not (tmp_path / "library/LRD/failed").exists()


def test_cmp_credential_defaults():
    cfg = Config()
    assert cfg.llm.api_key_env == "CMP_LLM_API_KEY"
    assert cfg.email.username_env == "CMP_MAIL"
    assert cfg.email.password_env == "CMP_MAIL_SMTP_PASSWORD"
    assert cfg.mineru.api_key_env == "MINERU_API_KEY"
