"""Stable, API-generated short descriptions for authored-paper references."""

from __future__ import annotations

import json
import re

from pydantic import BaseModel, Field, field_validator

from .core import digest, save, utcnow

LABEL_VERSION = "authored-references-v1"


class ShortReference(BaseModel):
    id: str
    description: str = Field(min_length=4, max_length=56)

    @field_validator("description")
    @classmethod
    def concise_english(cls, value):
        if re.search(r"[\u4e00-\u9fff]", value) or "…" in value or "..." in value or "\n" in value:
            raise ValueError("Use a concise English description without ellipses")
        return value.strip()


class ReferenceLabels(BaseModel):
    papers: list[ShortReference]


def author_year(card):
    authors = card.get("authors") or []
    year = card.get("year")
    match = re.match(r"(.+?)-((?:19|20)\d{2})-", card["paper_id"])
    if authors and isinstance(authors[0], str):
        first = authors[0].strip()
        surname = first.split(",")[0] if "," in first else first.split()[-1]
    else:
        surname = match[1] if match else "Authored work"
    year = year or (match[2] if match else "")
    return surname + ("+" + str(year) if year else "")


def fallback_reference(card):
    return {
        "paper_id": card["paper_id"],
        "reference": author_year(card) + " (" + card["title"] + ")",
        "title": card["title"],
        "doi": card.get("doi", ""),
        "provider": "metadata fallback",
    }


def read_references(root):
    path = root / "index/references.json"
    return json.loads(path.read_text()).get("papers", {}) if path.exists() else {}


def sync_references(root, cfg, llm, cards, *, prune=True):
    prior = read_references(root)
    entries, pending = ({} if prune else dict(prior)), []
    for card in cards:
        ident = card["paper_id"]
        key = digest(
            [
                LABEL_VERSION,
                llm.resolve(),
                cfg.llm.thinking,
                {k: card.get(k) for k in ("title", "authors", "year", "card")},
            ]
        )
        old = prior.get(ident, {})
        if old.get("source_hash") == key and not llm.fresh:
            entries[ident] = old
        else:
            pending.append((card, key))
    for offset in range(0, len(pending), 24):
        packet = pending[offset : offset + 24]
        aliases = {f"P{i}": (card, key) for i, (card, key) in enumerate(packet)}
        result = llm.ask(
            "Generate a short, precise English description for EVERY authored paper. These will be "
            "displayed as Author+year (description). Use 2–7 words, at most 56 characters; no ellipses. "
            "Distinguish papers from the same author/year by their actual scientific contribution. "
            "Use established abbreviations such as X-ray, AGN, LLRD or eROSITA where accurate; "
            "do not invent acronyms. Return each supplied ID exactly once. No new scientific claims.",
            {
                "papers": [
                    {
                        "id": alias,
                        "author_year": author_year(card),
                        "title": card["title"],
                        "summary": card["card"]["summary"],
                        "contributions": card["card"]["contributions"],
                    }
                    for alias, (card, _) in aliases.items()
                ],
                "existing_descriptions": [e["reference"] for e in entries.values()],
            },
            ReferenceLabels,
        )
        ids = [p.id for p in result.papers]
        if len(ids) != len(set(ids)) or set(ids) != set(aliases):
            raise RuntimeError("Short reference generation omitted or duplicated paper IDs")
        for item in result.papers:
            card, key = aliases[item.id]
            entries[card["paper_id"]] = {
                **fallback_reference(card),
                "description": item.description,
                "reference": author_year(card) + " (" + item.description + ")",
                "source_hash": key,
                "provider": "USTC API",
                "model": llm.model,
                "thinking": cfg.llm.thinking,
                "version": LABEL_VERSION,
                "generated": utcnow(),
            }
    labels = [e["reference"] for e in entries.values()]
    if len(labels) != len(set(labels)):
        raise RuntimeError("Authored short references are ambiguous; descriptions must be distinct")
    save(root / "index/references.json", {"papers": entries})
    return entries
