"""MinerU v4 local-file upload, result polling and ZIP decoding."""

from __future__ import annotations

import base64
import io
import json
import os
import time
import zipfile
from pathlib import PurePosixPath

import httpx


def unpack_result(content):
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        files = {}
        for member in archive.infolist():
            path = PurePosixPath(member.filename)
            if path.is_absolute() or ".." in path.parts or "\\" in member.filename:
                raise ValueError("MinerU returned an invalid archive path")
            if not member.is_dir():
                files[path] = member
        candidates = [p for p in files if p.name == "full.md"]
        if not candidates:
            candidates = [p for p in files if p.suffix.lower() == ".md"]
        if len(candidates) != 1:
            raise ValueError("MinerU archive must contain one main Markdown document")
        main = candidates[0]
        entry = {"md_content": archive.read(files[main]).decode("utf-8"), "images": {}}
        for path, member in files.items():
            if path.is_relative_to(main.parent / "images"):
                relative = path.relative_to(main.parent / "images")
                entry["images"][str(relative)] = base64.b64encode(archive.read(member)).decode()
            elif path.parent == main.parent and path.name.endswith("content_list.json"):
                entry["content_list"] = json.loads(archive.read(member))
        return entry


def convert_cloud(pdf, cfg):
    key = os.environ.get(cfg.api_key_env)
    if not key:
        raise RuntimeError("Missing environment variable: " + cfg.api_key_env)
    base = cfg.cloud_url.rstrip("/")
    auth = {"Authorization": "Bearer " + key}
    deadline = time.monotonic() + cfg.timeout_seconds

    def timeout():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError("MinerU cloud conversion timed out")
        return min(120, remaining)

    def api_data(response):
        response.raise_for_status()
        body = response.json()
        if body.get("code") != 0:
            raise RuntimeError("MinerU cloud API error code: " + str(body.get("code")))
        return body["data"]

    with httpx.Client(trust_env=cfg.use_proxy) as client:
        print("MinerU: requesting cloud upload...", flush=True)
        data = api_data(
            client.post(
                base + "/file-urls/batch",
                headers=auth,
                timeout=timeout(),
                json={
                    "files": [{"name": pdf.name, "data_id": "cite-my-paper"}],
                    "model_version": cfg.model_version,
                    "language": cfg.language,
                    "enable_formula": True,
                    "enable_table": True,
                },
            )
        )
        batch_id = data["batch_id"]
        upload = data["file_urls"][0]
        if isinstance(upload, dict):
            upload = upload["url"]
        # Signed storage URLs do not receive the MinerU API token.
        with pdf.open("rb") as source:
            client.put(upload, content=source, timeout=timeout()).raise_for_status()
        last_state = None
        while True:
            results = api_data(
                client.get(base + "/extract-results/batch/" + batch_id, headers=auth, timeout=timeout())
            ).get("extract_result", [])
            item = next((r for r in results if r.get("file_name") == pdf.name), None)
            if item is None and len(results) == 1:
                item = results[0]
            state = item.get("state") if item else "pending"
            if state != last_state:
                print("MinerU: " + str(state), flush=True)
                last_state = state
            if state == "failed":
                raise RuntimeError("MinerU cloud parsing failed; check the task in your MinerU dashboard")
            if state == "done":
                response = client.get(item["full_zip_url"], timeout=timeout(), follow_redirects=True)
                response.raise_for_status()
                entry = unpack_result(response.content)
                return {"results": {pdf.stem: entry}, "_archive": response.content, "batch_id": batch_id}
            time.sleep(min(5, timeout()))
