"""Resumable scientific work units; BM25 orders complete batches, never removes cards."""

from __future__ import annotations

import json

from .recovery import recover
from .core import PROMPT_VERSION, digest, save, utcnow
from .hierarchy import route
from .retrieval import RetrievalIndex
from .science import Analysis, CapsuleNotes, analysis_body, chunks, screen, verify_evidence
from .arxiv import check_citation
from .references import read_references, fallback_reference


class Work:
    def __init__(self, root, llm):
        self.root, self.llm = root, llm
        self.events = []
        self.references = read_references(root)

    def step(self, stage, inputs, compute):
        ident = digest([PROMPT_VERSION, self.llm.resolve(), self.llm.cfg.llm.thinking, stage, inputs])
        path = self.root / "state/work" / (ident + ".json")
        if path.exists() and not self.llm.fresh:
            old = json.loads(path.read_text())
            if old["status"] == "complete":
                self.events.append({"stage": stage, "id": ident, "status": "cached"})
                return old["result"]
        record = {"stage": stage, "id": ident, "status": "pending", "updated": utcnow()}
        save(path, record)
        try:
            value = compute()
        except Exception as exc:
            from .pipeline import safe_error

            record["error"] = safe_error(exc)
            save(path, {**record, "status": "retry"})
            self.events.append({**record, "status": "retry"})
            raise
        save(path, {**record, "status": "complete", "result": value})
        self.events.append({**record, "status": "complete"})
        return value

    def batches(self, paper, cards):
        by_id = {c["paper_id"]: c for c in cards}
        order = RetrievalIndex(cards, self.llm.cfg.retrieval).select(paper)["candidate_ids"]
        size = self.llm.cfg.retrieval.card_batch_size
        return [[by_id[i] for i in order[n : n + size]] for n in range(0, len(order), size)]

    def screening(self, paper, cards, snapshots):
        routing = self.step(
            "direction-routing",
            [paper, {d: s["version"] for d, s in snapshots.items()}],
            lambda: route(self.llm, paper, snapshots),
        )
        ids = {i for values in routing["directions"].values() for i in values}
        related = [c for c in cards if c["paper_id"] in ids]
        matches, checked, failures = [], [], []
        for batch in self.batches(paper, related):
            batch_ids = [c["paper_id"] for c in batch]
            try:
                answer = self.step(
                    "card-screen",
                    [paper, batch],
                    lambda batch=batch, batch_ids=batch_ids: screen(
                        self.llm, [{**paper, "_candidate_ids": batch_ids}], batch
                    )[paper["id"]],
                )
                matches.extend(answer["matches"])
                checked.extend(batch_ids)
            except Exception as exc:
                from .pipeline import safe_error

                failures.append(batch_ids)
                failure_reason = safe_error(exc)
        return {
            "id": paper["id"],
            "matches": matches,
            "retrieved_ids": sorted(ids),
            "checked_ids": checked,
            "pending_batches": failures,
            "failure_reason": failure_reason if failures else "",
            "complete": not failures,
            "routing": routing,
        }

    def capsule(self, paper, full):
        text = analysis_body(full, paper)
        parts = list(chunks(text, self.llm.cfg.llm.chunk_chars))
        extracted = []
        for part in parts:

            def extract(part=part):
                result = recover(
                    self.llm,
                    "Read this scientific text into a reusable English evidence capsule. Preserve "
                    "physical questions, populations, measurements, mechanisms, methods, comparisons "
                    "and limitations, including negative findings. Include exact short quotes and "
                    "section/character locations. For LRD X-rays retain observed/rest bands, redshift, "
                    "normalization, geometry and response/count/flux assumptions. Cover this whole "
                    "portion, rather than selecting contributions for particular authored papers. "
                    "Compress rather than copying paragraphs: at most 8 findings of at most 50 words each, "
                    "4 evidence quotes under 220 characters each, and 3 short limitations. "
                    "Keep the whole response under 650 words while preserving key numbers and assumptions.",
                    {"paper": {k: paper[k] for k in ("id", "title")}, **part},
                    CapsuleNotes,
                ).model_dump()
                if not result["findings"]:
                    raise RuntimeError("Empty scientific capsule; extraction remains pending")
                result["evidence"] = verify_evidence(result["evidence"], text)
                return {**result, "source_location": part["location"]}

            extracted.append(self.step("fulltext-extraction", [paper["id"], part], extract))
        return {
            "parts": extracted,
            "source_hash": digest(text),
            "characters": len(text),
            "original_characters": len(full["text"]),
            "chunks": len(parts),
        }

    def review(self, paper, full, cards, screening):
        capsule = self.capsule(paper, full)
        ids = set(screening["retrieved_ids"])
        related = [c for c in cards if c["paper_id"] in ids]
        pairs, checked, failed = [], [], []
        summary = ""
        for batch in self.batches(paper, related):
            batch_ids = [c["paper_id"] for c in batch]

            def compare(batch=batch, batch_ids=batch_ids):
                answer = recover(
                    self.llm,
                    "Compare the reusable scientific evidence capsule with EVERY authored card. "
                    "Return exactly one pair per supplied paper_id, including unrelated assessments. "
                    "Set uncertain=true only when the specific scientific link itself is unclear. "
                    "Different objects, samples, or redshifts and competing explanations can still establish a "
                    "clear link if they address a concrete common mechanism, observable, or method. "
                    "Describe limits on comparing the findings separately. "
                    "The NEW paper could cite OUR work, never reverse that direction. Keep broad "
                    "scientific comparisons and disagreements; generic shared tools alone score zero. "
                    "Relevance 0=unrelated,1=background,2=indirect scientific link,3=direct,4=central. "
                    "Contact value 0=no concrete use,1=background,2=specific comparison,3=directly useful "
                    "observation/method/counterexample,4=central to their current argument. "
                    "Provide email_reason as one complete English sentence of at most 30 words, "
                    "explaining the specific connection without ellipses. Name the authored work using its supplied short reference; never say Both papers or our paper. Use English and quote only capsule evidence. If a concrete open question about the link can be answered from the new paper, set "
                    "needs_source_check=true and supply exact capsule source_locations to revisit. "
                    "Flag missing evidence; do not infer "
                    'unreported results. Set suggested_message="". Under 1000 words.',
                    {
                        "paper": {k: paper[k] for k in ("id", "title", "abstract")},
                        "capsule": capsule,
                        "authored_cards": [
                            {
                                **{k: c[k] for k in ("paper_id", "title", "card")},
                                "reference": self.references.get(c["paper_id"], fallback_reference(c))[
                                    "reference"
                                ],
                            }
                            for c in batch
                        ],
                    },
                    Analysis,
                ).model_dump()
                actual = [p["paper_id"] for p in answer["pairs"]]
                if len(actual) != len(set(actual)) or set(actual) != set(batch_ids):
                    raise RuntimeError("Full-text comparison omitted card IDs; retry pending")
                requests = [p for p in answer["pairs"] if p.get("needs_source_check")]
                if requests:
                    portions = {
                        p["location"]: p
                        for p in chunks(analysis_body(full, paper), self.llm.cfg.llm.chunk_chars)
                    }
                    for pair in requests:
                        locations = pair["source_locations"]
                        if not locations or not set(locations) <= portions.keys():
                            pair["source_check_limited"] = True
                    requests = [p for p in requests if not p.get("source_check_limited")]
                if requests:
                    locations = {loc for p in requests for loc in p["source_locations"]}
                    targeted = recover(
                        self.llm,
                        "Resolve these comparison uncertainties using ONLY the requested original source portions. "
                        "Return exactly one pair per requested paper_id, preserve scientific caveats and exact "
                        "evidence locations. Set needs_source_check=false when resolved; otherwise keep true. "
                        "Use English. Set suggested_message to an empty string.",
                        {
                            "paper": paper,
                            "initial_pairs": requests,
                            "authored_cards": [
                                c for c in batch if c["paper_id"] in {p["paper_id"] for p in requests}
                            ],
                            "source_portions": [portions[loc] for loc in sorted(locations)],
                        },
                        Analysis,
                    ).model_dump()
                    returned = [p["paper_id"] for p in targeted["pairs"]]
                    if len(returned) != len(set(returned)) or set(returned) != {
                        p["paper_id"] for p in requests
                    }:
                        raise RuntimeError("Targeted source check omitted card IDs")
                    for pair in targeted["pairs"]:
                        if pair.get("needs_source_check"):
                            pair["source_check_limited"] = True
                    replacements = {p["paper_id"]: p for p in targeted["pairs"]}
                    answer["pairs"] = [replacements.get(p["paper_id"], p) for p in answer["pairs"]]
                return answer

            try:
                answer = self.step(
                    "fulltext-comparison", ["evidence-limits-v2", paper["id"], capsule, batch], compare
                )
                summary = summary or answer["summary"]
                for pair in answer["pairs"]:
                    card = next(c for c in batch if c["paper_id"] == pair["paper_id"])
                    pair = {
                        **pair,
                        "citation": check_citation(card, full),
                        "evidence": verify_evidence(pair["evidence"], analysis_body(full, paper)),
                    }
                    pairs.append(pair)
                checked.extend(batch_ids)
            except Exception as exc:
                from .pipeline import safe_error

                failed.append(batch_ids)
                failure_reason = safe_error(exc)
        complete = not failed
        return {
            "paper": paper,
            "level": "fulltext" if complete else "partial fulltext (comparisons pending)",
            "summary": summary or capsule["parts"][0]["findings"][0],
            "pairs": pairs,
            "contacts": full["contacts"],
            "source_format": full.get("source_format", "html"),
            "suggested_message": "",
            "directions": screening["routing"]["directions"],
            "coverage": {
                **{k: v for k, v in capsule.items() if k != "parts"},
                "complete": complete,
                "checked_ids": checked,
                "pending_batches": failed,
                "failure_reason": failure_reason if failed else "",
                "references_checked_separately": True,
                "per_direction": {
                    d: {
                        "complete": set(ids) <= set(checked),
                        "checked_ids": sorted(set(ids) & set(checked)),
                        "pending_ids": sorted(set(ids) - set(checked)),
                    }
                    for d, ids in screening["routing"]["directions"].items()
                },
            },
        }


def fair_order(candidates, directions):
    """Round-robin direction queues with unique incoming versions."""
    queues = {
        d: [c for c in candidates if d in c[1].get("routing", {}).get("directions", {})] for d in directions
    }
    seen, result = set(), []
    while any(queues.values()):
        for queue in queues.values():
            while queue and queue[0][0]["id"] in seen:
                queue.pop(0)
            if queue:
                item = queue.pop(0)
                seen.add(item[0]["id"])
                result.append(item)
    return result
