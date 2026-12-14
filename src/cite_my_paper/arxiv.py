from __future__ import annotations

import json
import re
import subprocess
import xml.etree.ElementTree as ET
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

from .core import CATEGORIES, Config, Network, digest, save

ATOM = {"a": "http://www.w3.org/2005/Atom", "o": "http://a9.com/-/spec/opensearch/1.1/"}


def parse_atom(xml: str):
    tree = ET.fromstring(xml)
    out = []
    for entry in tree.findall("a:entry", ATOM):

        def get(k, entry=entry):
            return (entry.findtext("a:" + k, "", ATOM) or "").strip()

        url = get("id").replace("http://", "https://")
        ident = url.split("/abs/")[-1]
        if not re.fullmatch(r"(?:\d{4}\.\d{4,5}|[a-z-]+(?:\.[A-Z]{2})?/\d{7})(?:v\d+)?", ident):
            raise RuntimeError("Unexpected arXiv identifier in API response")
        out.append(
            {
                "id": ident,
                "base_id": re.sub(r"v\d+$", "", ident),
                "url": url,
                "title": " ".join(get("title").split()),
                "abstract": " ".join(get("summary").split()),
                "published": get("published"),
                "updated": get("updated"),
                "authors": [x.findtext("a:name", "", ATOM) for x in entry.findall("a:author", ATOM)],
                "categories": [x.get("term") for x in entry.findall("a:category", ATOM)],
            }
        )
    total = int(tree.findtext("o:totalResults", str(len(out)), ATOM))
    return out, total


def in_dates(p, start: date, end: date, revisions: bool):
    dates = [p["published"][:10]] + ([p["updated"][:10]] if revisions else [])
    return any(start.isoformat() <= d <= end.isoformat() for d in dates)


def discover(root: Path, cfg: Config, net: Network, start: date, end: date):
    cats = expand_categories(cfg.arxiv.categories)
    begin, finish = start.strftime("%Y%m%d") + "0000", end.strftime("%Y%m%d") + "2359"
    category_query = "(" + " OR ".join("cat:" + c for c in sorted(set(cats))) + ")"
    query = category_query + f" AND submittedDate:[{begin} TO {finish}]"
    # lastUpdatedDate is a sort key, not a documented date-range search field.
    # Scan category results newest-update first to include revisions of older submissions.
    cache = (
        root
        / "cache/discovery"
        / (
            digest(["v2", query, cfg.arxiv.include_revisions, datetime.now(timezone.utc).date().isoformat()])
            + ".json"
        )
    )
    if cache.exists():
        return json.loads(cache.read_text())
    out = {}
    queries = [(query, False)]
    if cfg.arxiv.include_revisions:
        queries.append((category_query, True))
    for search_query, revision_scan in queries:
        offset = 0
        while True:
            page_cache = (
                root
                / "cache/discovery-pages"
                / (
                    digest([search_query, offset, 200, datetime.now(timezone.utc).date().isoformat()])
                    + ".json"
                )
            )
            if page_cache.exists():
                cached = json.loads(page_cache.read_text())
                page, total = cached["page"], cached["total"]
            else:
                r = net.request(
                    "GET",
                    "https://export.arxiv.org/api/query",
                    arxiv=True,
                    params={
                        "search_query": search_query,
                        "start": offset,
                        "max_results": 200,
                        "sortBy": "lastUpdatedDate",
                        "sortOrder": "descending",
                    },
                )
                page, total = parse_atom(r.text)
                save(page_cache, {"page": page, "total": total})
            if not page and offset < total:
                raise RuntimeError("Incomplete arXiv pagination; discovery watermark not advanced")
            for paper in page:
                if in_dates(paper, start, end, cfg.arxiv.include_revisions):
                    out[paper["id"]] = paper
            offset += len(page)
            if offset >= total or (revision_scan and page and page[-1]["updated"][:10] < start.isoformat()):
                break
            if offset >= 30000:
                raise RuntimeError(
                    "arXiv history exceeds API paging limit; use a more recent range or narrower category"
                )
    result = list(out.values())
    save(cache, result)
    return result


def safe_join(url, href):
    try:
        return urljoin(url, href)
    except ValueError:
        return ""


def parse_html(html: str, url: str):
    soup = BeautifulSoup(html, "html.parser")
    for el in soup.select("script, style, nav, header, footer"):
        el.decompose()
    article = soup.select_one("article") or soup.select_one(".ltx_document")
    if not article or len(article.get_text(" ", strip=True)) < 500:
        raise ValueError("HTML does not contain a usable full-text article")
    for math in article.select("math"):
        math.replace_with(math.get("alttext") or math.get_text(" ", strip=True))
    sections = []
    for node in article.select("section.ltx_section, section.ltx_appendix, section.ltx_bibliography"):
        if node.find_parent("section", class_="ltx_section"):
            continue
        heading = node.find(re.compile("^h[1-6]$"))
        sections.append(
            {
                "kind": "references" if "ltx_bibliography" in node.get("class", []) else "body",
                "title": heading.get_text(" ", strip=True) if heading else "Section",
                "anchor": node.get("id", ""),
                "text": node.get_text(" ", strip=True),
            }
        )
    if not sections:
        sections = [{"title": "Full text", "anchor": "", "text": article.get_text(" ", strip=True)}]
    refs = article.select(".ltx_bibitem")
    references = [
        {
            "text": x.get_text(" ", strip=True),
            "links": [safe_join(url, a["href"]) for a in x.select("a[href]")],
        }
        for x in refs
    ]
    contacts = []
    for a in article.select('a[href^="mailto:"]'):
        email = a["href"][7:].split("?")[0]
        if not re.fullmatch(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", email):
            continue
        creator = a.find_parent(class_="ltx_creator")
        name = creator.select_one(".ltx_personname") if creator else None
        author = name.get_text(" ", strip=True) if name else ""
        context = creator.get_text(" ", strip=True) if creator else a.parent.get_text(" ", strip=True)
        affiliations = []
        if creator:
            for node in creator.select(".ltx_role_affiliation"):
                text = re.sub(r"^Affiliation:\s*", "", node.get_text(" ", strip=True)).strip()
                if text and text not in affiliations:
                    affiliations.append(text)
            for link in creator.select('a[href^="#"]'):
                target = soup.find(id=link["href"][1:])
                if target and (
                    "affiliation" in " ".join(target.get("class", []))
                    or target.select_one(".ltx_role_affiliation")
                ):
                    text = re.sub(r"^Affiliation:\s*", "", target.get_text(" ", strip=True)).strip()
                    if text and text not in affiliations:
                        affiliations.append(text)
        contacts.append(
            {
                "email": email,
                "author": author,
                "affiliation": "; ".join(affiliations),
                "context": context,
                "source": url,
                "corresponding_explicit": bool(re.search(r"correspond", context, re.I)),
            }
        )
    raw_text = article.get_text(" ", strip=True)
    for email in sorted(set(re.findall(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", raw_text))):
        if email not in {c["email"] for c in contacts}:
            pos = raw_text.find(email)
            context = raw_text[max(0, pos - 180) : pos + len(email) + 100]
            contacts.append(
                {
                    "email": email,
                    "context": context,
                    "source": url,
                    "corresponding_explicit": bool(re.search(r"correspond", context, re.I)),
                }
            )
    unique_contacts = {}
    for contact in contacts:
        key = contact["email"].casefold()
        if key not in unique_contacts or (not unique_contacts[key].get("author") and contact.get("author")):
            unique_contacts[key] = contact
    contacts = list(unique_contacts.values())
    # Include author block and abstract, not only numbered sections.
    text = article.get_text("\n", strip=True)
    for section in sections:
        text += f"\n\n## {section['title']}\nSource: {url}#{section['anchor']}"
    return {
        "parser_version": 4,
        "url": url,
        "text": text,
        "sections": sections,
        "references": references,
        "references_available": bool(references),
        "contacts": contacts,
    }


def fulltext(root: Path, net: Network, paper):
    folder = root / "cache/arxiv" / paper["base_id"] / paper["id"].split("v")[-1]
    folder.mkdir(parents=True, exist_ok=True)
    save(folder / "metadata.json", paper)
    if (folder / "sections.json").exists():
        cached = json.loads((folder / "sections.json").read_text())
        if cached.get("parser_version") == 4:
            return cached
    try:
        data = html_source(folder, net, paper)
    except (httpx.HTTPStatusError, ValueError) as exc:
        if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code not in (404, 410):
            raise
        data = pdf_source(folder, net, paper)
    (folder / "paper.md").write_text(data["text"])
    save(folder / "sections.json", data)
    return data


def html_source(folder, net, paper):
    source = folder / "source.html"
    if source.exists():
        return parse_html(source.read_text(), "https://arxiv.org/html/" + paper["id"])
    abs_response = net.request("GET", paper["url"], arxiv=True)
    soup = BeautifulSoup(abs_response.text, "html.parser")
    links = [safe_join(paper["url"], a["href"]) for a in soup.select("a[href]") if "/html/" in a["href"]]
    url = next(
        (
            u
            for u in links
            if urlparse(u).hostname in {"arxiv.org", "export.arxiv.org"}
            and u.rstrip("/").endswith(paper["id"])
        ),
        None,
    )
    if not url:
        url = "https://arxiv.org/html/" + paper["id"]
    response = net.request("GET", url, arxiv=True)
    data = parse_html(response.text, url)
    (folder / "source.html").write_text(response.text)
    return data


def pdf_source(folder, net, paper):
    ident = paper["id"]
    if not re.search(r"v\d+$", ident):
        raise ValueError("PDF fallback requires a versioned arXiv ID")
    url = "https://arxiv.org/pdf/" + ident
    path = folder / "source.pdf"
    if not path.exists():
        response = net.request("GET", url, arxiv=True)
        if not response.content.startswith(b"%PDF-") or not response.url.path.removesuffix(".pdf").endswith(
            "/" + ident
        ):
            raise ValueError("Expected the requested arXiv PDF version")
        content = response.content
    else:
        content = path.read_bytes()
    try:
        raw = subprocess.run(
            ["pdftotext", "-enc", "UTF-8", "-", "-"],
            input=content,
            capture_output=True,
            check=True,
            timeout=90,
        ).stdout.decode("utf-8")
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise ValueError("PDF text extraction failed") from exc
    data = parse_pdf_text(raw, url)
    if not path.exists():
        temp = path.with_suffix(".tmp")
        temp.write_bytes(content)
        temp.replace(path)
    return data


def parse_pdf_text(raw, url):
    stamp = re.search(r"arXiv:\s*(\d{4}\.\d{4,5}v\d+)\s*\[", raw[:3000])
    if stamp and not url.endswith("/" + stamp[1]):
        raise ValueError("PDF identifier does not match the requested revision")
    parts = re.split(r"(?im)^\s*(?:\d+\.?\s+)?(?:references|bibliography)\s*$", raw, maxsplit=1)
    body = parts[0].strip()
    if len(body) < 500:
        raise ValueError("PDF has no usable text layer")
    refs = []
    if len(parts) == 2:
        bibliography, *appendix = re.split(r"(?im)(?=^APPENDIX(?:\s+[A-Z])?\b)", parts[1], maxsplit=1)
        if appendix:
            body += "\n" + appendix[0]
        entries = re.split(r"\n(?=\s*(?:\[\d+\]|[A-Z][^\n,]{1,35},\s+[A-Z]\.))", bibliography)
        refs = [{"text": " ".join(e.split()), "links": []} for e in entries if e.strip()]
    contacts = []
    first = body.split("\f")[0][:6000]
    for email in sorted(set(re.findall(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", first))):
        line = next(line for line in first.splitlines() if email in line)
        name = re.search(r"(?i)corresponding author:\s*([^<(,]+?)\s*[<(]", line)
        contacts.append(
            {
                "email": email,
                "author": name[1] if name else "",
                "affiliation": "",
                "source": url,
                "context": line,
                "corresponding_explicit": "correspond" in line.lower(),
            }
        )
    return {
        "parser_version": 4,
        "source_format": "pdf",
        "url": url,
        "text": body,
        "sections": [{"title": "Full text", "anchor": "", "kind": "body", "text": body}],
        "references": refs,
        "references_available": bool(refs),
        "contacts": contacts,
    }


def norm_title(text):
    return re.sub(r"[^a-z0-9]", "", text.lower())


def check_citation(card, full):
    if not full or not full["references_available"]:
        return {"status": "unknown", "evidence": "References unavailable"}
    doi = (card.get("doi") or "").lower()
    arxiv = card.get("ids", {}).get("arxiv", "")
    for ref in full["references"]:
        text = ref["text"] + " " + " ".join(ref["links"])
        normalized = norm_title(text)
        if (
            (doi and doi in text.lower())
            or (arxiv and arxiv in text)
            or (len(norm_title(card["title"])) > 25 and norm_title(card["title"]) in normalized)
        ):
            return {"status": "cited", "evidence": ref["text"]}
    if full.get("source_format") == "pdf":
        return {"status": "unknown", "evidence": "No verified identifier or title in PDF references"}
    # Author-year alone is ambiguous; do not claim absence when such a reference exists.
    first_author = card.get("authors", [""])[0] if card.get("authors") else ""
    surname = (
        first_author.split(",")[0].strip()
        if "," in first_author
        else (first_author.split()[-1] if first_author.split() else "")
    )
    for ref in full["references"]:
        if (
            surname
            and re.search(r"\b" + re.escape(surname) + r"\b", ref["text"], re.I)
            and str(card.get("year")) in ref["text"]
        ):
            return {"status": "unknown", "evidence": "Ambiguous author-year reference: " + ref["text"]}
    return {"status": "not_found", "evidence": "No identifier/title match in extracted references"}


def expand_categories(categories):
    aliases = {"galaxies": "astro-ph.GA", "high-energy": "astro-ph.HE", "cosmology": "astro-ph.CO"}
    out = []
    for category in categories:
        category = aliases.get(category.lower(), category)
        if category == "astro-ph.*":
            out.extend(CATEGORIES)
        elif category.startswith("astro-ph.") and category not in CATEGORIES:
            raise ValueError("Unknown astro-ph subcategory: " + category)
        elif not re.fullmatch(r"[A-Za-z-]+(?:\.[A-Z]{2})?", category):
            raise ValueError("Invalid arXiv category: " + category)
        else:
            out.append(category)
    if not out:
        raise ValueError("Select at least one category")
    return sorted(set(out))


def matches_categories(paper, categories):
    return not paper.get("categories") or bool(set(paper["categories"]) & set(expand_categories(categories)))
