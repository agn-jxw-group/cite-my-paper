from __future__ import annotations

import json
import re
from typing import Literal, Annotated
from pathlib import Path

from pydantic import BaseModel, Field, create_model, field_validator

from .recovery import recover
from .core import PROMPT_VERSION, Config, LLM, digest, save
from .retrieval import RetrievalIndex


class Evidence(BaseModel):
    quote: str
    location: str


class Card(BaseModel):
    summary: str
    contributions: list[str]
    methods: list[str]
    keywords: list[str]
    relevant_scenarios: list[str]
    evidence: list[Evidence]


ConnectionType = Literal[
    "direct_science", "physical_mechanism", "specific_method", "generic_method", "unrelated"
]
SCIENTIFIC_CONNECTIONS = {"direct_science", "physical_mechanism", "specific_method"}


def passes_screen(match: dict) -> bool:
    return match["relevance"] >= 2 and match.get("connection_type") in SCIENTIFIC_CONNECTIONS


class Match(BaseModel):
    paper_id: str
    connection_type: ConnectionType
    relevance: int = Field(ge=0, le=4)
    contact_value: int = Field(ge=0, le=4)
    reason: str
    uncertain: bool = False


class ScreenItem(BaseModel):
    id: str
    matches: list[Match]


class Screening(BaseModel):
    papers: list[ScreenItem]


class Notes(BaseModel):
    findings: list[str]
    evidence: list[Evidence]
    limitations: list[str]


class CapsuleEvidence(Evidence):
    quote: str = Field(max_length=220)
    location: str = Field(max_length=300)


class CapsuleNotes(BaseModel):
    findings: list[Annotated[str, Field(max_length=500)]] = Field(min_length=1, max_length=8)
    evidence: list[CapsuleEvidence] = Field(max_length=4)
    limitations: list[Annotated[str, Field(max_length=300)]] = Field(max_length=3)


class PairAnalysis(BaseModel):
    uncertain: bool = Field(
        description="True if the scientific connection remains uncertain; explicitly assess every pair."
    )
    email_reason: str = Field(
        default="",
        max_length=220,
        description="One complete English sentence explaining the specific scientific connection, at most 30 words; no ellipses or unfinished clauses.",
    )

    @field_validator("email_reason")
    @classmethod
    def complete_email_sentence(cls, value):
        value = value.strip()
        if value and ("..." in value or "…" in value or not value.endswith((".", "!", "?"))):
            raise ValueError("email_reason must be a complete sentence without ellipses")
        return value

    needs_source_check: bool = False
    source_locations: list[str] = Field(default_factory=list)
    paper_id: str
    connection_type: ConnectionType
    relevance: int = Field(ge=0, le=4)
    contact_value: int = Field(ge=0, le=4)
    citation_scenario: str = Field(
        description="Where the NEW arXiv paper could cite OUR authored contribution; never the reverse direction."
    )
    relationship: str
    reason: str
    evidence: list[Evidence]
    limitations: list[str]


class Analysis(BaseModel):
    summary: str
    pairs: list[PairAnalysis]
    suggested_message: str


def chunks(text: str, limit: int):
    # No truncation: split large paragraphs as well as whole sections.
    for start in range(0, len(text), limit):
        line = text.count("\n", 0, start) + 1
        yield {
            "location": f"lines {line}+; chars {start}:{min(len(text), start + limit)}",
            "text": text[start : start + limit],
        }


def verify_evidence(items: list[dict], source: str):
    def norm(s):
        return re.sub(r"\s+", " ", s).strip()

    clean = norm(source)
    return [{**x, "verified": bool(x.get("quote")) and norm(x["quote"]) in clean} for x in items]


def load_library(root: Path, cfg: Config, topic=None):
    root = root.resolve()
    base = (root / cfg.library.root).resolve()
    papers = []
    for path in sorted(base.glob("*/*/paper.md")):
        group = path.parent.parent.name
        meta_path = path.parent / "meta.json"
        meta = json.loads(meta_path.read_text()) if meta_path.exists() else {}
        extra_directions = meta.get("directions", [])
        if not isinstance(extra_directions, list) or any(
            not isinstance(d, str) or not d.strip() for d in extra_directions
        ):
            raise RuntimeError("meta.json directions must be a list of nonempty direction names")
        directions = list(dict.fromkeys([group, *extra_directions]))
        if topic and topic not in directions:
            continue
        text = path.read_text()
        papers.append(
            {
                "paper_id": path.parent.name,
                "topic": group,
                "directions": directions,
                **({"subgroups": meta["subgroups"]} if meta.get("subgroups") else {}),
                "title": meta.get("title", path.parent.name),
                "doi": meta.get("doi", ""),
                "ids": meta.get("ids", {}),
                "authors": meta.get("authors", []),
                "year": meta.get("year"),
                "text": text,
                "hash": digest(text),
                "path": str(path.relative_to(root)),
            }
        )
    if len({p["paper_id"] for p in papers}) != len(papers):
        raise RuntimeError(
            "Duplicate authored paper directory IDs; keep one original and use meta.json directions"
        )
    return papers


def build_library(root: Path, cfg: Config, llm: LLM, topic=None, memo=None):
    papers = load_library(root, cfg, topic)
    cards = []
    for paper in papers:
        memo_key = digest({k: v for k, v in paper.items() if k != "text"})
        if memo is not None and memo_key in memo:
            cards.append(memo[memo_key])
            continue
        prior_path = root / "index/cards" / (paper["paper_id"] + ".json")
        if prior_path.exists() and not llm.fresh:
            prior = json.loads(prior_path.read_text())
            if (
                prior.get("hash") == paper["hash"]
                and prior.get("model") == llm.resolve()
                and prior.get("language") == "en"
                and prior.get("thinking", False) == cfg.llm.thinking
            ):
                prior.update({k: v for k, v in paper.items() if k != "text"})
                save(prior_path, prior)
                render_card(prior, prior_path)
                cards.append(prior)
                if memo is not None:
                    memo[memo_key] = prior
                continue
        print(f"Contribution card: {paper['title']}", flush=True)
        if len(paper["text"]) <= 200000:
            card = llm.ask(
                "Read the entire authored paper and build a concise contribution card. "
                "Use at most 5 contributions, 5 methods, 8 keywords, 5 scenarios, and 4 exact "
                "short evidence quotes. Under 650 words total. Locations: section titles or line numbers.",
                {"title": paper["title"], "full_text": paper["text"]},
                Card,
            ).model_dump()
        else:
            notes = []
            for part in chunks(paper["text"], cfg.llm.chunk_chars):
                notes.append(
                    llm.ask(
                        "Extract at most 3 findings, 3 short evidence quotes and 2 limitations "
                        "from this portion of our authored paper. Under 350 words total.",
                        {"title": paper["title"], **part},
                        Notes,
                    ).model_dump()
                )
            card = llm.ask(
                "Build a concise contribution card from all extracted notes. Under 650 words.",
                {"title": paper["title"], "notes": notes},
                Card,
            ).model_dump()
        if re.search(
            r"[\u4e00-\u9fff]",
            json.dumps({k: v for k, v in card.items() if k != "evidence"}, ensure_ascii=False),
        ):
            raise RuntimeError("Contribution card narrative must be English")
        card["evidence"] = verify_evidence(card["evidence"], paper["text"])
        record = {k: v for k, v in paper.items() if k != "text"}
        record["card"] = card
        record["language"] = "en"
        record["model"] = llm.model
        record["thinking"] = cfg.llm.thinking
        record["prompt_version"] = PROMPT_VERSION
        save(root / "index/cards" / (paper["paper_id"] + ".json"), record)
        render_card(record, root / "index/cards" / (paper["paper_id"] + ".json"))
        cards.append(record)
        if memo is not None:
            memo[memo_key] = record
    save(root / "index/library-build.json", {"model": llm.model, "usage": llm.usage, "cards": len(cards)})
    return cards


def read_cards(root: Path, cfg: Config, topic=None):
    papers = load_library(root, cfg, topic)
    cards = []
    for p in papers:
        path = root / "index/cards" / (p["paper_id"] + ".json")
        if not path.exists():
            raise RuntimeError("Run library build first")
        card = json.loads(path.read_text())
        if card["hash"] != p["hash"]:
            raise RuntimeError("Library changed: run library build")
        cards.append(card)
    return papers, cards


def screen(llm: LLM, papers, cards):
    allowed_by_paper = {}
    index = RetrievalIndex(cards, llm.cfg.retrieval) if cards else None
    for paper in papers:
        allowed_by_paper[paper["id"]] = set(
            paper.get("_candidate_ids", index.select(paper)["candidate_ids"] if index else [])
        )
    to_alias = {c["paper_id"]: f"C{i}" for i, c in enumerate(cards)}
    from_alias = {v: k for k, v in to_alias.items()}
    compact_papers = [
        {k: p[k] for k in ("id", "title", "abstract") if k in p}
        | {"candidate_ids": [to_alias[i] for i in sorted(allowed_by_paper[p["id"]])]}
        for p in papers
    ]
    result = recover(
        llm,
        "Screen EVERY supplied new paper against our authored cards. Return one item per incoming ID. "
        "Use English, with each reason under 60 words. Score relevance: 0=unrelated, 1=generic background, "
        "2=concrete indirect scientific link, 3=direct contribution-level link, 4=central shared problem. "
        "Classify each connection: direct_science (same question, population or diagnostic), "
        "physical_mechanism (shared specific physics, even across populations), specific_method "
        "(the actual specialized method/data product contributed by our paper), generic_method "
        "(generic statistics, Bayesian inference, signal processing, or instrumentation), unrelated. "
        "Keep broad scientific comparisons and disagreements. Generic use of Bayesian inference, "
        "Comptonization in an unrelated context without a shared physical question, window functions, "
        "or detector electronics alone is not a contribution-level match. For example, generic SBI on "
        "gravitational waves or MKID readout is generic_method, not an AGN soft-excess match. "
        "Uncertainty does not upgrade relevance. contact_value measures whether authors could use our "
        "specific contribution in their present paper; no substantive overlap implies contact_value=0. "
        "Return exactly one match assessment for EVERY supplied candidate ID, including unrelated IDs. "
        "Use compact C identifiers as paper_id. Score unrelated matches zero. "
        "Contact value: 0=no concrete use; 1=background; 2=specific comparison; "
        "3=directly useful observation/method/counterexample; 4=central contribution to the current argument.",
        {
            "new_papers": compact_papers,
            "authored_cards": [
                {"paper_id": to_alias[c["paper_id"]], "title": c["title"], "card": c["card"]} for c in cards
            ],
        },
        Screening,
    )
    by_id = {p.id: p.model_dump() for p in result.papers}
    if len(by_id) != len(papers) or set(by_id) != {p["id"] for p in papers}:
        raise RuntimeError("Screening omitted/duplicated paper IDs")
    for ident, item in by_id.items():
        item["retrieved_ids"] = sorted(allowed_by_paper[ident])
        for match in item["matches"]:
            match["paper_id"] = from_alias.get(match["paper_id"], match["paper_id"])
    allowed = {c["paper_id"] for c in cards}
    if any(m["paper_id"] not in allowed for p in by_id.values() for m in p["matches"]):
        raise RuntimeError("Screening returned unknown authored paper")
    if any(
        m["paper_id"] not in allowed_by_paper[ident] for ident, item in by_id.items() for m in item["matches"]
    ):
        raise RuntimeError("Screening returned a paper outside its retrieved candidates")
    for ident, item in by_id.items():
        ids = [m["paper_id"] for m in item["matches"]]
        if len(ids) != len(set(ids)) or set(ids) != allowed_by_paper[ident]:
            raise RuntimeError("Screening coverage incomplete; missing card IDs remain pending")
    return by_id


def analyze(llm: LLM, paper, fulltext, cards):
    result_schema = Analysis
    if cards:
        allowed_type = Literal[tuple(c["paper_id"] for c in cards)]
        pair_schema = create_model("AuthoredPair", __base__=PairAnalysis, paper_id=(allowed_type, ...))
        result_schema = create_model("Analysis", __base__=Analysis, pairs=(list[pair_schema], ...))
    instructions = (
        "Analyze scientific connections to our authored contributions. pair.paper_id MUST be our authored "
        "directory ID from authored_cards, NEVER the new paper arxiv ID. "
        "citation_scenario must identify where the NEW paper can cite OUR authored paper, NOT where we can cite theirs. "
        "Classify connection_type using the same scientific versus generic-method distinction as screening. "
        "Be generous about scientific comparisons and specialized methodological links. Distinguish contact value from reading "
        "interest: a merely hypothetical use as an example/dataset, or generic shared statistics/instruments, "
        "has contact_value=0 unless this paper actually needs that specific contribution. "
        "Provide email_reason as one complete English sentence of at most 30 words, without ellipses. "
        "Give English analysis. Set suggested_message to an empty string; drafting occurs only after ranking. "
        "At most 3 short exact quotes per pair. Under 1000 words total. "
        "For LRD X-rays record observed/rest bands, normalization, geometry and response/count/flux assumptions."
    )
    cards = [{k: c[k] for k in ("paper_id", "title", "doi", "card") if k in c} for c in cards]
    cards = [
        {**c, "card": {k: v for k, v in c["card"].items() if k in {"summary", "contributions", "methods"}}}
        for c in cards
    ]
    if len(fulltext) <= 200000:
        result = llm.ask(
            instructions, {"paper": paper, "authored_cards": cards, "full_text": fulltext}, result_schema
        ).model_dump()
        count = 1
    else:
        notes = []
        for part in chunks(fulltext, llm.cfg.llm.chunk_chars):
            notes.append(
                llm.ask(
                    "Read this new-paper portion and identify scientific connections to authored contributions. "
                    "Include indirect comparisons, methods and disagreements. At most 3 findings and 3 exact "
                    "short quotes with supplied location. Under 350 words total.",
                    {"paper": paper, "authored_cards": cards, **part},
                    Notes,
                ).model_dump()
            )
        result = llm.ask(
            instructions, {"paper": paper, "authored_cards": cards, "notes": notes}, result_schema
        ).model_dump()
        count = len(notes)
    allowed = {c["paper_id"] for c in cards}
    if any(p["paper_id"] not in allowed for p in result["pairs"]):
        raise RuntimeError("Analysis returned unknown authored paper")
    for p in result["pairs"]:
        p["evidence"] = verify_evidence(p["evidence"], fulltext)
    result["coverage"] = {"characters": len(fulltext), "chunks": count, "complete": True}
    return result


def render_card(record: dict, path: Path):
    card = record["card"]
    lines = [
        "# " + record["title"],
        "",
        "Directions: " + ", ".join(record.get("directions", [record["topic"]])),
        "",
        card["summary"],
        "",
    ]
    for key, label in [
        ("contributions", "Contributions"),
        ("methods", "Methods"),
        ("keywords", "Keywords"),
        ("relevant_scenarios", "Relevant research scenarios"),
    ]:
        lines += ["## " + label, ""] + ["- " + item for item in card[key]] + [""]
    lines += ["## Source evidence", ""]
    for evidence in card["evidence"]:
        lines += [
            "> " + evidence["quote"],
            "Location: " + evidence["location"],
            "Exact-quote verification: " + str(evidence.get("verified", "not checked")),
            "",
        ]
    path.with_suffix(".md").write_text("\n".join(lines))


def translate_cards(root: Path, cfg: Config, llm: LLM):
    """Translate existing cards via API; never silently replace scientific evidence."""
    from datetime import datetime, timezone
    from shutil import copy2

    _papers, records = read_cards(root, cfg)
    entry = create_model(
        "EnglishCard", paper_id=(Literal[tuple(r["paper_id"] for r in records)], ...), card=(Card, ...)
    )
    bundle = create_model("EnglishCards", cards=(list[entry], ...))
    translated = llm.ask(
        "Translate ALL existing contribution cards into English, without adding scientific interpretation "
        "or changing numerical values. Return one card per original paper_id. Keep evidence quotes and "
        "locations verbatim. All summary, contributions, methods, keywords and scenarios must be English.",
        {"cards": [{"paper_id": r["paper_id"], "card": r["card"]} for r in records]},
        bundle,
    )
    by_id = {r.paper_id: r.card.model_dump() for r in translated.cards}
    if set(by_id) != {r["paper_id"] for r in records} or len(by_id) != len(translated.cards):
        raise RuntimeError("Translation omitted or duplicated contribution cards")
    for card in by_id.values():
        narrative = json.dumps({k: v for k, v in card.items() if k != "evidence"}, ensure_ascii=False)
        if re.search(r"[\u4e00-\u9fff]", narrative):
            raise RuntimeError("Card translation contains non-English narrative; original cards retained")
    archive = (
        root / "index/archive" / datetime.now(timezone.utc).strftime("cards-before-English-%Y%m%dT%H%M%SZ")
    )
    archive.mkdir(parents=True)
    for record in records:
        path = root / "index/cards" / (record["paper_id"] + ".json")
        copy2(path, archive / path.name)
        original = record["card"]
        record["card"] = {**by_id[record["paper_id"]], "evidence": original["evidence"]}
        record["language"] = "en"
        record["translation"] = {
            "provider": "USTC API",
            "model": llm.model,
            "source_card_hash": digest(original),
            "prompt_version": PROMPT_VERSION,
        }
        save(path, record)
        render_card(record, path)
    save(
        root / "index/translation-usage.json",
        {"model": llm.model, "usage": llm.usage, "cards": len(records), "archive": str(archive)},
    )
    return records


def analysis_body(full, paper):
    sections = full.get("sections", [])
    if not sections or (len(sections) == 1 and sections[0]["title"] == "Full text"):
        return full["text"]
    body = [paper["title"], paper.get("abstract", "")]
    for section in sections:
        if section.get("kind") == "references" or re.match(
            r"^(?:[0-9.]+\s*)?(?:references|bibliography|acknowledg)", section["title"], re.I
        ):
            continue
        body.append(
            "## "
            + section["title"]
            + "\nSource: "
            + full["url"]
            + "#"
            + section["anchor"]
            + "\n"
            + section["text"]
        )
    return "\n\n".join(body)


class Draft(BaseModel):
    message: str


def draft_message(llm, row, cards):
    from .policy import contact_pair

    useful = sorted(
        [p for p in row["pairs"] if contact_pair(p, llm.cfg)],
        key=lambda p: (p["relevance"], p["contact_value"]),
        reverse=True,
    )[:3]
    ids = {p["paper_id"] for p in useful}
    references = [
        {k: c[k] for k in ("paper_id", "title", "doi") if k in c} for c in cards if c["paper_id"] in ids
    ]
    return llm.ask(
        "Write a concise collegial English message (under 220 words) introducing OUR relevant contributions to the new paper's authors. Use only supplied evidence. For abstract-only candidates never claim to have read the full text. Do not demand a citation.",
        {
            "paper": {k: row["paper"][k] for k in ("id", "title", "abstract")},
            "level": row["level"],
            "summary": row["summary"],
            "pairs": useful,
            "references": references,
        },
        Draft,
    ).message
