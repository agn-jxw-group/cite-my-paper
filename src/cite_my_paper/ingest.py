"""Import an authored PDF through a local or cloud MinerU API."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import tempfile
from pathlib import Path

import httpx

from .core import save, utcnow


def component(value: str) -> str:
    if not value.strip() or value in {".", ".."} or any(c in value for c in "/\\\x00"):
        raise ValueError("Library and paper names must be single directory names")
    return value


def import_pdf(root, cfg, pdf, direction, *, name=None, metadata=None, api_url=None):
    pdf = pdf.expanduser().resolve()
    if not pdf.is_file() or pdf.suffix.lower() != ".pdf":
        raise ValueError("Provide an existing PDF file")
    direction = component(direction)
    name = component(name or pdf.stem)
    base = (root / cfg.library.root).resolve()
    target = base / direction / name
    if not target.resolve().is_relative_to(base):
        raise ValueError("Destination must be inside the configured library")
    if target.exists() or any(p.parent.name == name for p in base.glob("*/*/paper.md")):
        raise ValueError("Paper name already exists; choose another --name or update its existing Markdown")
    meta = json.loads(metadata.read_text()) if metadata else {}
    if not isinstance(meta, dict):
        raise ValueError("Metadata must be a JSON object")
    directions = meta.get("directions", [])
    if not isinstance(directions, list) or any(not isinstance(d, str) or not d.strip() for d in directions):
        raise ValueError("Metadata directions must be a list of direction names")
    url = (api_url or cfg.mineru.api_url).rstrip("/") + "/file_parse"
    form = {
        "backend": cfg.mineru.backend,
        "lang_list": cfg.mineru.language,
        "parse_method": "auto",
        "formula_enable": "true",
        "table_enable": "true",
        "return_md": "true",
        "return_images": "true",
        "return_content_list": "true",
        "response_format_zip": "false",
    }
    cloud = not api_url and (
        cfg.mineru.provider == "cloud"
        or (cfg.mineru.provider == "auto" and bool(os.environ.get(cfg.mineru.api_key_env)))
    )
    try:
        if cloud:
            from .mineru_cloud import convert_cloud

            data = convert_cloud(pdf, cfg.mineru)
        else:
            with (
                httpx.Client(trust_env=cfg.mineru.use_proxy, timeout=cfg.mineru.timeout_seconds) as client,
                pdf.open("rb") as source,
            ):
                response = client.post(url, data=form, files={"files": (pdf.name, source, "application/pdf")})
                response.raise_for_status()
                data = response.json()
    except httpx.HTTPError as exc:
        raise RuntimeError(
            f"MinerU conversion failed ({type(exc).__name__}); check MinerU settings and connectivity"
        ) from None
    if not isinstance(data, dict):
        raise ValueError("MinerU returned an invalid response")
    results = data.get("results", {})
    entry = results.get(pdf.stem) if isinstance(results, dict) else None
    if entry is None and isinstance(results, dict) and len(results) == 1:
        entry = next(iter(results.values()))
    if entry is None:
        entry = data
    md = entry.get("md_content") if isinstance(entry, dict) else None
    if not isinstance(md, str) or not md.strip():
        raise ValueError("MinerU returned no Markdown; no paper was added")
    target.parent.mkdir(parents=True, exist_ok=True)
    # Build off-library, then publish a complete paper folder in one rename.
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".ingest-") as temporary:
        staged = Path(temporary) / "paper"
        staged.mkdir()
        images = entry.get("images", {})
        if not isinstance(images, dict):
            raise ValueError("MinerU returned invalid images")
        for filename, encoded in images.items():
            relative = Path(filename)
            if relative.parts and relative.parts[0] == "images":
                relative = Path(*relative.parts[1:])
            image = staged / "images" / relative
            if not relative.parts or relative.is_absolute() or ".." in relative.parts:
                raise ValueError("MinerU returned an invalid image path")
            if not isinstance(encoded, str):
                raise ValueError("MinerU returned invalid image data")
            payload = encoded.split(",", 1)[1] if encoded.startswith("data:") else encoded
            image.parent.mkdir(parents=True, exist_ok=True)
            image.write_bytes(base64.b64decode(payload, validate=True))
        (staged / "paper.md").write_text(md, encoding="utf-8")
        if cloud:
            (staged / "mineru-result.zip").write_bytes(data["_archive"])
        shutil.copy2(pdf, staged / "source.pdf")
        heading = re.search(r"^#\s+(.+)$", md, re.MULTILINE)
        meta.setdefault("title", heading.group(1).strip() if heading else pdf.stem)
        save(staged / "meta.json", meta)
        if entry.get("content_list") is not None:
            save(staged / "content_list.json", entry["content_list"])
        save(
            staged / "import.json",
            {
                "provider": "MinerU",
                "mode": "cloud" if cloud else "local",
                "backend": cfg.mineru.model_version if cloud else cfg.mineru.backend,
                "batch_id": data.get("batch_id"),
                "imported": utcnow(),
                "source_filename": pdf.name,
                "source_sha256": hashlib.sha256(pdf.read_bytes()).hexdigest(),
                "version": data.get("version"),
            },
        )
        staged.rename(target)
    return target
