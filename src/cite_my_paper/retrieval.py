"""BM25 ordering only. Scientific routing defines membership, never lexical scores."""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict

STOP = set(
    "a an the of to in on for and or with by from as at is are was were this that our we their paper study results using based via into its it be have has show analysis observations".split()
)
ALIASES = {
    "agn": "active galactic nuclei",
    "ag n": "active galactic nuclei",
    "lrds": "little red dots",
    "lrd": "little red dots",
    "llrds": "local little red dots",
    "llrd": "local little red dots",
    "sed": "spectral energy distribution",
    "seds": "spectral energy distribution",
    "xray": "x ray",
    "x-rays": "x ray",
    "x-ray": "x ray",
    "uv": "ultraviolet",
}


def terms(text):
    text = text.lower()
    for alias, expanded in ALIASES.items():
        text = re.sub(r"\b" + re.escape(alias) + r"\b", expanded, text)
    words = re.findall(r"[a-z][a-z0-9]+", text)
    return [
        w[:-1] if len(w) > 4 and w.endswith("s") and not w.endswith("ss") else w
        for w in words
        if w not in STOP
    ]


def compact_card(record, budget=1200):
    c = record["card"]
    result = {
        "paper_id": record["paper_id"],
        "title": record["title"][:180],
        "summary": c["summary"][:300],
        "contributions": [x[:240] for x in c["contributions"][:4]],
        "keywords": c["keywords"][:10],
    }
    import json

    while len(json.dumps(result, ensure_ascii=False)) > budget:
        if len(result["contributions"]) > 1:
            result["contributions"].pop()
        elif result["keywords"]:
            result["keywords"].pop()
        elif len(result["summary"]) > 80:
            result["summary"] = result["summary"][:-40]
        elif result["contributions"] and len(result["contributions"][0]) > 80:
            result["contributions"][0] = result["contributions"][0][:-40]
        else:
            break
    return result


class RetrievalIndex:
    def __init__(self, cards, cfg):
        self.cards = {c["paper_id"]: c for c in cards}
        self.cfg = cfg
        self.docs = {}
        self.df = Counter()
        self.topics = defaultdict(list)
        for card in cards:
            c = card["card"]
            text = " ".join(
                [
                    card["title"],
                    card["title"],
                    c["summary"],
                    *c["keywords"],
                    *c["contributions"],
                    *c["methods"],
                    *c["relevant_scenarios"],
                ]
            )
            doc = Counter(terms(text))
            self.docs[card["paper_id"]] = doc
            self.df.update(doc.keys())
            self.topics[card.get("topic", "ungrouped")].append(card["paper_id"])
        self.average = sum(sum(d.values()) for d in self.docs.values()) / max(1, len(self.docs))

    def select(self, paper):
        query = Counter(terms(paper["title"] + " " + paper.get("abstract", "")))
        scores = {}
        for ident, doc in self.docs.items():
            length = sum(doc.values())
            score = 0.0
            for word in query:
                tf = doc[word]
                if tf:
                    idf = math.log(1 + (len(self.docs) - self.df[word] + 0.5) / (self.df[word] + 0.5))
                    score += idf * tf * 2.2 / (tf + 1.2 * (0.25 + 0.75 * length / max(1, self.average)))
            scores[ident] = score
        ranked = sorted(scores, key=lambda i: (-scores[i], i))
        selected = ranked
        return {
            "paper_id": paper["id"],
            "candidate_ids": selected,
            "scores": {i: round(scores[i], 5) for i in selected},
            "fallback": not any(scores.values()),
            "method": "BM25 ordering; all supplied cards retained",
        }

    def batches(self, papers, batch_size):
        """Compatibility iterator: every selected card visited in bounded batches."""
        for paper in papers:
            route = self.select(paper)
            ids = route["candidate_ids"]
            for offset in range(0, len(ids), self.cfg.card_batch_size):
                batch_ids = ids[offset : offset + self.cfg.card_batch_size]
                short = {k: paper[k] for k in ("id", "title", "abstract")}
                short["_candidate_ids"] = batch_ids
                yield [short], [self.cards[i] for i in batch_ids], [route]
