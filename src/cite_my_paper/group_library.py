"""Inventory a SciX library and stage verified first-author papers for topic review."""

from __future__ import annotations

import csv
import json
import os
import re
import shutil
import tempfile
import unicodedata
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel

from .arxiv import parse_html
from .core import digest, save
from .ingest import import_pdf
from .science import build_library, load_library

LIBRARY_ID = "1PmcLsiyTA-E3bj1oHdObw"
SCIX = "https://api.adsabs.harvard.edu/v1"
ROSTER = (
    "Jun-Xian Wang",
    "Zhen-Yi Cai",
    "Teng Liu",
    "Zhen-Bo Su",
    "Yi-Zhen Ye",
    "Shi-Jiang Chen",
    "Si-Yang Wu",
    "Xue-Qian Yu",
    "Bo-Yuan Zhang",
    "Hao-Chen Wang",
    "Li-Bo Yu",
    "Hao Sou",
    "Hao-Zhe Dong",
    "Xu Wang",
    "Liang Wu",
    "Jia-Lai Kang",
    "Wen-Yong Kang",
    "Wenke Ren",
    "Ying Ding",
    "Lu-Xin Ren",
    "Wentao Lu",
    "Wen Hu",
    "Xu-Liang Fan",
)
FIELDS = "bibcode,alternate_bibcode,title,author,doi,identifier,year,pub,property,doctype,links_data"
ARXIV_ID = re.compile(r"(?:\d{4}\.\d{4,5}|[a-z-]+(?:\.[A-Z]{2})?/\d{7})(?:v\d+)?$", re.I)
GROUP_STATE = "state/group-library"


def normalize_name(name):
    parts = name.split(",", 1)
    if len(parts) == 2:
        family, given = parts
    else:
        given, _, family = name.strip().rpartition(" ")

    def clean(text):
        return "".join(
            c for c in unicodedata.normalize("NFKD", text.casefold()) if c.isascii() and c.isalpha()
        )

    return clean(family), clean(given)


def first_author(authors):
    if not authors or not authors[0]:
        return "review", ""
    family, given = normalize_name(authors[0])
    for name in ROSTER:
        expected_family, expected_given = normalize_name(name)
        if (family, given) == (expected_family, expected_given):
            return "matched", name
    if (
        not family
        or not given
        or len(given) <= 2
        and any(family == normalize_name(n)[0] and given[:1] == normalize_name(n)[1][:1] for n in ROSTER)
    ):
        return "review", ""
    return "excluded", ""


def scix_get(client, endpoint, **params):
    response = client.get(SCIX + endpoint, params=params)
    if response.status_code in {401, 403}:
        raise RuntimeError(f"SciX HTTP {response.status_code}: token lacks access to the requested resource")
    response.raise_for_status()
    return response.json()


def fetch_snapshot(library_id=LIBRARY_ID, bibcodes=None):
    token = next(
        (os.environ[k] for k in ("SCIX_API_TOKEN", "ADS_API_TOKEN", "ADS_DEV_KEY") if os.environ.get(k)), ""
    )
    if not token:
        raise RuntimeError("Set SCIX_API_TOKEN (or ADS_API_TOKEN) to retrieve SciX metadata")
    with httpx.Client(timeout=45, headers={"Authorization": "Bearer " + token}) as client:
        if bibcodes is None:
            bibcodes = []
            total = None
            while total is None or len(bibcodes) < total:
                page = scix_get(
                    client, f"/biblib/libraries/{library_id}", raw="true", rows=2000, start=len(bibcodes)
                )
                reported = page["metadata"]["num_documents"]
                if total is not None and total != reported:
                    raise RuntimeError("SciX library changed during pagination; rerun the inventory")
                total = reported
                docs = page["documents"]
                if (
                    len(set(bibcodes + docs)) != len(bibcodes) + len(docs)
                    or not docs
                    and len(bibcodes) < total
                ):
                    raise RuntimeError("SciX library returned repeated or missing pages")
                bibcodes.extend(docs)
            if len(bibcodes) != total:
                raise RuntimeError("SciX library count does not match the fetched identifiers")
        if any(not re.fullmatch(r"[A-Za-z0-9.&+:-]{19}", code) for code in bibcodes):
            raise ValueError("Invalid ADS bibcode in source list")
        if len(set(bibcodes)) != len(bibcodes):
            raise ValueError("Duplicate bibcode in source list")
        records = {}
        for offset in range(0, len(bibcodes), 25):
            batch = bibcodes[offset : offset + 25]
            query = " OR ".join(f'bibcode:"{code}"' for code in batch)
            page = scix_get(client, "/search/query", q=query, fl=FIELDS, rows=200)["response"]
            if len(page["docs"]) != page["numFound"]:
                raise RuntimeError("SciX metadata response was truncated")
            for doc in page["docs"]:
                for code in [doc["bibcode"], *doc.get("alternate_bibcode", [])]:
                    if code in batch and (code not in records or doc["bibcode"] == code):
                        records[code] = doc
    return {"library_id": library_id, "bibcodes": bibcodes, "records": records}


def ids_of(doc):
    dois = {
        d.casefold()
        for d in doc.get("doi", [])
        if d.lower().startswith("10.") and not d.lower().startswith("10.48550/")
    }
    arxiv = set()
    for value in doc.get("identifier", []):
        ident = re.sub(r"^(?:arxiv:|10\.48550/arxiv\.)", "", value, flags=re.I)
        if ARXIV_ID.fullmatch(ident):
            arxiv.add(re.sub(r"v\d+$", "", ident, flags=re.I))
    return dois, arxiv


def group_inventory(snapshot, overrides=None):
    overrides = overrides or {}
    if len(set(snapshot["bibcodes"])) != len(snapshot["bibcodes"]):
        raise ValueError("Snapshot contains repeated bibcodes")
    entries = []
    clusters = []
    for code in snapshot["bibcodes"]:
        doc = snapshot["records"].get(code, {})
        authors = doc.get("author", [])
        status, author = first_author(authors)
        if code in overrides:
            if status != "review" or overrides[code] not in (*ROSTER, "exclude"):
                raise ValueError(f"Invalid reviewed first-author decision for {code}")
            author = overrides[code]
            status = "excluded" if author == "exclude" else "matched"
        record = dict(
            bibcode=code,
            title=(doc.get("title") or [""])[0],
            first_author=authors[0] if authors else "",
            matched_author=author,
            status=status,
            work_id="",
            detail="",
        )
        entries.append(record)
        if status != "matched":
            continue
        doi, arxiv = ids_of(doc)
        keys = {
            ("bibcode", code),
            ("bibcode", doc["bibcode"]),
            *(("doi", d) for d in doi),
            *(("arxiv", d.casefold()) for d in arxiv),
        }
        touching = [group for group in clusters if group["keys"] & keys]
        members = [(record, doc)]
        for group in touching:
            clusters.remove(group)
            keys.update(group["keys"])
            members.extend(group["members"])
        clusters.append({"keys": keys, "members": members})
    works = []
    for group in clusters:
        members = group["members"]
        members.sort(key=lambda item: ("REFEREED" not in item[1].get("property", []), item[0]["bibcode"]))
        primary, doc = members[0]
        arxiv = sorted(key for kind, key in group["keys"] if kind == "arxiv")
        dois, _ = ids_of(doc)
        code = primary["bibcode"]
        work_id = "scix-" + digest(arxiv[0] if arxiv else next(iter(sorted(dois)), code))[:16]
        for record, _ in members:
            record["work_id"] = work_id
            record["status"] = "matched" if record is primary else "duplicate"
        works.append(
            dict(
                id=work_id,
                title=primary["title"],
                authors=doc["author"],
                year=doc.get("year"),
                doi=next(iter(sorted(dois)), ""),
                ids={
                    "bibcode": doc["bibcode"],
                    "bibcodes": sorted(record["bibcode"] for record, _ in members),
                    "arxiv": arxiv[0] if arxiv else "",
                },
                sources=[x for _, x in members],
            )
        )
    return entries, works


def write_inventory(state, entries, progress):
    state.mkdir(parents=True, exist_ok=True)
    path = state / "inventory.csv"
    with path.with_suffix(".csv.tmp").open("w", newline="") as stream:
        writer = csv.DictWriter(
            stream,
            fieldnames=[
                "bibcode",
                "title",
                "first_author",
                "matched_author",
                "status",
                "work_id",
                "detail",
                "fulltext",
            ],
        )
        writer.writeheader()
        for row in entries:
            info = progress.get(row["work_id"], {})
            writer.writerow(
                {**row, "detail": info.get("detail", row["detail"]), "fulltext": info.get("status", "")}
            )
    path.with_suffix(".csv.tmp").replace(path)


def stage_config(cfg):
    return cfg.model_copy(
        update={"library": cfg.library.model_copy(update={"root": GROUP_STATE + "/staged"})}
    )


def stage_works(root, cfg, net, works, progress, limit=None):
    state = root / GROUP_STATE
    staged = state / "staged/unassigned"
    staged.mkdir(parents=True, exist_ok=True)
    reuse = cfg.model_copy(
        update={"library": cfg.library.model_copy(update={"root": GROUP_STATE + "/reuse"})}
    )
    local = load_library(root, cfg) + load_library(root, reuse)
    attempts = 0
    for work in works:
        target = staged / work["id"]
        if (target / "paper.md").exists():
            progress[work["id"]] = {"status": "staged"}
            continue
        if limit is not None and attempts >= limit:
            break
        attempts += 1
        supplied = work["ids"]
        similar = next(
            (
                p
                for p in local
                if (
                    work["doi"]
                    and work["doi"].casefold() == p["doi"].casefold()
                    or supplied["arxiv"]
                    and supplied["arxiv"].casefold() == p["ids"].get("arxiv", "").casefold()
                    or set(supplied["bibcodes"]) & {p["ids"].get("bibcode"), *p["ids"].get("bibcodes", [])}
                )
            ),
            None,
        )
        meta = {k: work[k] for k in ("title", "authors", "year", "doi", "ids")}
        try:
            with tempfile.TemporaryDirectory(dir=staged, prefix=".import-") as tmp:
                folder = Path(tmp) / "document"
                folder.mkdir()
                arxiv = supplied["arxiv"]
                if similar:
                    shutil.copytree((root / similar["path"]).parent, folder, dirs_exist_ok=True)
                else:
                    if arxiv:
                        url = "https://arxiv.org/html/" + arxiv
                        try:
                            response = net.request("GET", url, arxiv=True, max_attempts=1)
                            text = parse_html(response.text, str(response.url))["text"]
                            (folder / "paper.md").write_text(text)
                        except httpx.HTTPStatusError as exc:
                            if exc.response.status_code not in (404, 410):
                                raise
                        except ValueError:
                            pass
                    if not (folder / "paper.md").exists():
                        pdf_url = public_pdf(work)
                        if not pdf_url:
                            progress[work["id"]] = {
                                "status": "missing_fulltext",
                                "detail": "No verified open PDF link",
                            }
                            continue
                        is_arxiv = urlsplit(pdf_url).hostname in {"arxiv.org", "export.arxiv.org"}
                        response = net.request("GET", pdf_url, arxiv=is_arxiv, max_attempts=1)
                        if not response.content.startswith(b"%PDF"):
                            raise ValueError("Open link did not return a PDF")
                        pdf = Path(tmp) / "source.pdf"
                        pdf.write_bytes(response.content)
                        shutil.rmtree(folder)
                        imported = import_pdf(
                            Path(tmp), stage_config(cfg), pdf, "unassigned", name=work["id"]
                        )
                        imported.rename(folder)
                save(folder / "meta.json", meta)
                folder.rename(target)
            progress[work["id"]] = {"status": "staged"}
        except (httpx.HTTPError, RuntimeError, ValueError, OSError) as exc:
            from .pipeline import safe_error

            progress[work["id"]] = {"status": "retry", "detail": safe_error(exc)}
            if "cooldown" in str(exc).lower() or "429" in str(exc):
                break
        finally:
            save(state / "progress.json", progress)
    return Counter(item["status"] for item in progress.values())


def public_pdf(work):
    if work["ids"]["arxiv"]:
        return "https://arxiv.org/pdf/" + work["ids"]["arxiv"]
    for doc in work["sources"]:
        for value in doc.get("links_data", []):
            link = json.loads(value) if isinstance(value, str) else value
            url = link.get("url", "")
            path = urlsplit(url).path.lower()
            if (
                link.get("access") == "open"
                and url.startswith("https://")
                and (".pdf" in path or path.rstrip("/").endswith("/pdf"))
            ):
                return url
    return None


class Topic(BaseModel):
    name: str
    boundary: str
    paper_ids: list[str]


class TopicProposal(BaseModel):
    topics: list[Topic]


def suggest_topics(root, cfg, llm, approved=None):
    state = root / GROUP_STATE
    cards = build_library(root, stage_config(cfg), llm)
    if not cards:
        raise ValueError("Stage at least one full-text paper before suggesting topics")
    topics = {topic["name"]: {**topic, "paper_ids": []} for topic in (approved or {}).get("topics", [])}
    for offset in range(0, len(cards), 24):
        batch = cards[offset : offset + 24]
        result = llm.ask(
            "Suggest stable research topics for this group's arXiv digest. Use short English topic names. "
            "Reuse existing topic names and boundaries where suitable; add a topic only for a distinct "
            "research area. Assign every paper; include a concise scientific boundary per new topic. "
            "A paper may belong to more than one topic. Return only supplied paper IDs.",
            {
                "existing_topics": [{"name": t["name"], "boundary": t["boundary"]} for t in topics.values()],
                "papers": [
                    {"id": c["paper_id"], "title": c["title"], "summary": c["card"]["summary"]} for c in batch
                ],
            },
            TopicProposal,
        )
        expected = {c["paper_id"] for c in batch}
        actual = {i for t in result.topics for i in t.paper_ids}
        if actual != expected:
            raise RuntimeError("Topic proposal omitted or invented paper IDs")
        for topic in result.topics:
            if not topic.paper_ids:
                continue
            selected = topics.setdefault(
                topic.name, {"name": topic.name, "boundary": topic.boundary, "paper_ids": []}
            )
            selected["paper_ids"] = sorted(set(selected["paper_ids"]) | set(topic.paper_ids))
    proposal = {"approved": False, "topics": list(topics.values())}
    save(state / "topics.proposed.json", proposal)
    return proposal


def topic_slug(name):
    return re.sub(r"[^a-z0-9]+", "-", name.casefold()).strip("-")


def apply_topics(root, cfg, specification):
    state = root / GROUP_STATE
    source = state / "staged/unassigned"
    if specification.get("approved") is not True:
        raise ValueError("Set approved=true in the reviewed topics file before activating it")
    members = {}
    subgroup_members = {}
    for topic in specification["topics"]:
        name = topic_slug(topic["name"])
        if not name:
            raise ValueError("Topic name needs a usable directory name")
        for ident in topic["paper_ids"]:
            members.setdefault(ident, []).append(name)
        for subgroup in topic.get("subgroups", []):
            if not subgroup["name"].strip() or not set(subgroup["paper_ids"]) <= set(topic["paper_ids"]):
                raise ValueError("Each subgroup needs a name and paper IDs within its topic")
            for ident in subgroup["paper_ids"]:
                subgroup_members.setdefault(ident, {}).setdefault(name, []).append(subgroup["name"])
    staged = {p.parent.name for p in source.glob("*/paper.md")}
    if set(members) != staged or not staged:
        raise ValueError("Approved topics must account for every staged paper")
    base = root / cfg.library.root
    existing = {p.parent.name: p.parent for p in base.glob("*/*/paper.md")}
    for ident, names in members.items():
        previous = existing.get(ident)
        if previous and previous.parent.name not in names:
            raise ValueError(
                f"{ident} already has a different primary topic. Move that existing entry before re-applying."
            )
    for ident, names in members.items():
        names = list(dict.fromkeys(names))
        previous = existing.get(ident)
        target = previous or base / names[0] / ident
        meta = json.loads((source / ident / "meta.json").read_text())
        meta["directions"] = [d for d in names if d != target.parent.name]
        if ident in subgroup_members:
            meta["subgroups"] = subgroup_members[ident]
        if not previous:
            target.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=target.parent, prefix=".group-") as tmp:
                candidate = Path(tmp) / "paper"
                shutil.copytree(source / ident, candidate)
                save(candidate / "meta.json", meta)
                candidate.rename(target)
        else:
            save(target / "meta.json", meta)
    save(state / "topics.approved.json", specification)
    return len(members)
