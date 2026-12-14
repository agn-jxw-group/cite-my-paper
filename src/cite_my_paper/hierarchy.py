"""Versioned direction trees, complete source manifests and recall-oriented routing."""

from __future__ import annotations

import json
import re
from pathlib import Path

from pydantic import BaseModel, Field

from .recovery import recover
from .core import PROMPT_VERSION, digest, save, utcnow
from .science import build_library, load_library


class Group(BaseModel):
    name: str
    paper_ids: list[str]


class Groups(BaseModel):
    groups: list[Group]


class Contribution(BaseModel):
    text: str
    source_ids: list[str]


class Summary(BaseModel):
    summary: str = Field(min_length=1)
    contributions: list[Contribution] = Field(min_length=1)
    keywords: list[str]


def memberships(card):
    return card.get("directions", [card.get("topic", "ungrouped")])


def identity(direction):
    return digest(direction)[:16]


def source_hash(cards, cfg, model):
    return digest(
        [
            cards,
            cfg.retrieval.leaf_size,
            cfg.retrieval.children_per_node,
            model,
            cfg.llm.thinking,
            PROMPT_VERSION,
        ]
    )


def _read(path, default=None):
    return json.loads(path.read_text()) if path.exists() else default


def _summary(root, llm, payload, allowed):
    key = digest([PROMPT_VERSION, llm.resolve(), llm.cfg.llm.thinking, payload])
    path = root / "index/nodes" / (key + ".json")
    if path.exists() and not llm.fresh:
        return _read(path)
    aliases = {ident: f"P{n}" for n, ident in enumerate(sorted(allowed))}
    reverse = {v: k for k, v in aliases.items()}

    def encode(value, key=None):
        if key == "paper_id":
            return aliases[value]
        if key == "source_ids":
            return [aliases[i] for i in value]
        if isinstance(value, dict):
            return {k: encode(v, k) for k, v in value.items()}
        if isinstance(value, list):
            return [encode(v) for v in value]
        return value

    answer = llm.ask(
        "Summarize this research direction/subtopic in English. Preserve distinct contributions, "
        "physical questions, methods, comparisons and disagreements. Each contribution must cite "
        "valid source_ids supplied below. Do not invent contributions. Under 700 words.",
        encode(payload),
        Summary,
    ).model_dump()
    for contribution in answer["contributions"]:
        contribution["source_ids"] = [reverse.get(i, i) for i in contribution["source_ids"]]
    if any(not c["source_ids"] or not set(c["source_ids"]) <= allowed for c in answer["contributions"]):
        raise RuntimeError("Summary contains missing or unknown contribution source IDs")
    if re.search(r"[\u4e00-\u9fff]", json.dumps(answer, ensure_ascii=False)):
        raise RuntimeError("Direction summaries must be English")
    save(path, answer)
    return answer


def build_direction(root, cfg, llm, direction, cards, previous=None):
    """Keep established leaf membership stable; rebuild content-addressed affected nodes only."""
    by_id = {c["paper_id"]: c for c in cards}
    current = set(by_id)
    seeded = {}
    for ident, card in by_id.items():
        for name in card.get("subgroups", {}).get(direction, []):
            seeded.setdefault(name, set()).add(ident)
    leaves = [
        {"id": digest([direction, name])[:16], "name": name, "source_ids": sorted(ids)}
        for name, ids in seeded.items()
    ]
    pinned = {i for ids in seeded.values() for i in ids}
    assigned = set(pinned)
    for node in (previous or {}).get("leaves", []):
        ids = (set(node["source_ids"]) & current) - pinned
        if ids:
            existing = next((n for n in leaves if n["name"] == node["name"]), None)
            if existing:
                existing["source_ids"] = sorted(set(existing["source_ids"]) | ids)
            else:
                leaves.append({"id": node["id"], "name": node["name"], "source_ids": sorted(ids)})
            assigned.update(ids)
    missing = sorted(current - assigned)
    # Newly added papers are classified against existing subtopics, in bounded packets.
    for offset in range(0, len(missing), 48):
        packet = missing[offset : offset + 48]
        grouped = llm.ask(
            "Group EVERY supplied authored paper into scientific subtopics in English. "
            "Reuse an existing subtopic name where appropriate; otherwise create a specific name. "
            "Unclear assignments belong to Other contributions. Return all paper IDs at least once. "
            "Never discard a paper for low similarity.",
            {
                "direction": direction,
                "existing_subtopics": [n["name"] for n in leaves],
                "cards": [
                    {"paper_id": i, "title": by_id[i]["title"], "card": by_id[i]["card"]} for i in packet
                ],
            },
            Groups,
        ).model_dump()["groups"]
        used = set()
        for group in grouped:
            ids = set(group["paper_ids"])
            if not ids <= set(packet):
                raise RuntimeError("Subtopic assignment contains unknown paper IDs")
            if not ids:
                continue
            name = group["name"] or "Other contributions"
            target = next((n for n in leaves if n["name"] == name), None)
            if target is None:
                target = {"id": digest([direction, name, packet])[:16], "name": name, "source_ids": []}
                leaves.append(target)
            target["source_ids"] = sorted(set(target["source_ids"]) | ids)
            used.update(ids)
        if set(packet) - used:
            leaves.append(
                {
                    "id": digest([direction, "other", packet])[:16],
                    "name": "Other contributions",
                    "source_ids": sorted(set(packet) - used),
                }
            )
    split = []
    for node in leaves:
        for offset in range(0, len(node["source_ids"]), cfg.retrieval.leaf_size):
            ids = node["source_ids"][offset : offset + cfg.retrieval.leaf_size]
            split.append(
                {
                    **node,
                    "id": node["id"] if offset == 0 else digest([node["id"], ids])[:16],
                    "source_ids": ids,
                    "children": [],
                    "unclassified": node["name"].lower().startswith("other contributions"),
                }
            )
    nodes = {}
    for node in split:
        node["content"] = _summary(
            root,
            llm,
            {
                "direction": direction,
                "subtopic": node["name"],
                "cards": [
                    {k: by_id[i][k] for k in ("paper_id", "title", "card")} for i in node["source_ids"]
                ],
            },
            set(node["source_ids"]),
        )
        nodes[node["id"]] = node
    level = [n["id"] for n in split]
    depth = 0
    # Always create a root direction card, even when it has a single leaf.
    while level:
        parents = []
        for offset in range(0, len(level), cfg.retrieval.children_per_node):
            children = level[offset : offset + cfg.retrieval.children_per_node]
            ids = sorted({i for c in children for i in nodes[c]["source_ids"]})
            ident = digest([direction, depth, children])[:16]
            node = {
                "id": ident,
                "name": direction
                if len(level) <= cfg.retrieval.children_per_node
                else f"{direction}: branch {depth + 1}.{offset // cfg.retrieval.children_per_node + 1}",
                "children": children,
                "source_ids": ids,
                "unclassified": False,
            }
            node["content"] = _summary(
                root,
                llm,
                {
                    "direction": direction,
                    "children": [
                        {
                            "name": nodes[c]["name"],
                            "content": nodes[c]["content"],
                            "source_ids": nodes[c]["source_ids"],
                        }
                        for c in children
                    ],
                },
                set(ids),
            )
            nodes[ident] = node
            parents.append(ident)
        if len(parents) == 1:
            root_id = parents[0]
            break
        level = parents
        depth += 1
    coverage = {i: [n["id"] for n in split if i in n["source_ids"]] for i in sorted(current)}
    if not coverage or any(not v for v in coverage.values()):
        raise RuntimeError("Direction source coverage incomplete")
    return {
        "direction": direction,
        "root": root_id,
        "nodes": nodes,
        "leaves": split,
        "coverage": coverage,
        "source_card_hashes": {i: digest(c) for i, c in by_id.items()},
        "source_hash": source_hash(cards, cfg, llm.resolve()),
        "model": llm.model,
        "thinking": cfg.llm.thinking,
        "prompt_version": PROMPT_VERSION,
        "created": utcnow(),
        "language": "en",
    }


def direction_markdown(snapshot):
    lines = ["# " + snapshot["direction"], "", "Model: " + snapshot["model"], ""]
    nodes = snapshot["nodes"]
    root_id = snapshot["root"]
    for node_id in [root_id, *(key for key in nodes if key != root_id)]:
        node = nodes[node_id]
        if node_id != root_id:
            lines += ["## " + node["name"], ""]
        lines += [node["content"]["summary"], ""]
        lines += [
            "- " + contribution["text"] + " [" + ", ".join(contribution["source_ids"]) + "]"
            for contribution in node["content"]["contributions"]
        ]
        lines.append("")
    return "\n".join(lines)


def sync_library(root: Path, cfg, llm, topic=None):
    """Failures pause affected directions without activating partial trees."""
    papers = load_library(root, cfg)
    directions = sorted(
        {d for p in papers for d in memberships(p)}
        | {x["direction"] for p in (root / "index/directions").glob("*/status.json") if (x := _read(p))}
    )
    snapshots, all_cards, statuses = {}, {}, {}
    memo = {}
    for direction in directions:
        if topic and direction != topic:
            continue
        base = root / "index/directions" / identity(direction)
        try:
            pointer = _read(base / "active.json", {})
            previous = _read(base / "versions" / (pointer.get("version", "-") + ".json"))
            if not any(direction in memberships(p) for p in papers):
                status = {"direction": direction, "status": "removed", "at": utcnow()}
                save(base / "status.json", status)
                statuses[direction] = status
                continue
            cards = build_library(root, cfg, llm, direction, memo=memo)
            wanted = source_hash(cards, cfg, llm.resolve())
            if previous and previous["source_hash"] == wanted and not llm.fresh:
                snapshot = previous
            else:
                snapshot = build_direction(root, cfg, llm, direction, cards, previous)
                version = digest(snapshot)
                snapshot["version"] = version
                # Stage all artifacts before atomically changing the active pointer.
                save(base / "versions" / (version + ".json"), snapshot)
                (base / "versions" / (version + ".md")).write_text(direction_markdown(snapshot))
                save(base / "active.json", {"version": version})
            snapshots[direction] = snapshot
            all_cards.update({c["paper_id"]: c for c in cards})
            status = {
                "direction": direction,
                "status": "ready",
                "version": snapshot["version"],
                "papers": len(cards),
                "leaves": len(snapshot["leaves"]),
                "at": utcnow(),
            }
        except Exception as exc:
            from .pipeline import safe_error

            status = {"direction": direction, "status": "paused", "error": safe_error(exc), "at": utcnow()}
        save(base / "status.json", status)
        statuses[direction] = status
    save(
        root / "index/library-build.json",
        {"model": llm.model, "usage": llm.usage, "cards": len(all_cards), "directions": statuses},
    )
    from .references import sync_references

    try:
        sync_references(root, cfg, llm, list(all_cards.values()), prune=topic is None)
        save(root / "index/reference-label-status.json", {"status": "ready"})
    except Exception as exc:
        from .pipeline import safe_error

        save(root / "index/reference-label-status.json", {"status": "retry", "error": safe_error(exc)})
        print("Short reference labels pending; full titles will be used until retry.", flush=True)
    lines = [
        "# Research direction cards",
        "",
        "Generated through the configured USTC API; source coverage is recorded in each JSON snapshot.",
        "",
    ]
    for status_path in sorted((root / "index/directions").glob("*/status.json")):
        status = _read(status_path)
        direction = status["direction"]
        version = status.get("version")
        relative = identity(direction) + "/versions/" + str(version) + ".md"
        lines.append(
            f"- [{direction}]({relative}) — {status['status']}"
            if version
            else f"- {direction} — {status['status']}"
        )
    path = root / "index/directions/index.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n")
    return list(all_cards.values()), snapshots, statuses


class Decision(BaseModel):
    id: str
    status: str  # validated below rather than silently accepting missing decisions
    reason: str


class Routing(BaseModel):
    decisions: list[Decision]


def routing_summary(node):
    content = node["content"]
    return {
        "id": node["id"],
        "name": node["name"],
        "summary": content["summary"],
        "keywords": content["keywords"],
        "contributions": [c["text"] for c in content["contributions"]],
    }


def route(llm, paper, snapshots):
    selected, audit = {}, []

    def inspect(nodes):
        decisions = {}
        for offset in range(0, len(nodes), 8):
            packet = nodes[offset : offset + 8]
            result = recover(
                llm,
                "Route this new abstract against EVERY supplied research summary. Return exactly one "
                "decision per ID: match, uncertain, or no. Keep broad physical comparisons, disagreements "
                "and specialized methods. Shared generic statistics or instruments alone is no. "
                "Summaries compress many contributions: use no only when confidently unrelated to the whole "
                "branch. If localization is broad or unclear use uncertain, which expands the entire subtree.",
                {
                    "paper": {k: paper[k] for k in ("id", "title", "abstract")},
                    "summaries": [routing_summary(n) for n in packet],
                },
                Routing,
            )
            ids = [d.id for d in result.decisions]
            if len(ids) != len(set(ids)) or set(ids) != {n["id"] for n in packet}:
                raise RuntimeError("Routing coverage incomplete; retry pending")
            for decision in result.decisions:
                if decision.status not in {"match", "uncertain", "no"}:
                    raise RuntimeError("Invalid routing decision")
                decisions[decision.id] = decision.status
                audit.append(decision.model_dump())
        return decisions

    roots = [s["nodes"][s["root"]] for s in snapshots.values()]
    root_decisions = inspect(roots)
    for direction, snapshot in snapshots.items():
        nodes = snapshot["nodes"]
        state = root_decisions[snapshot["root"]]
        if state == "no":
            continue
        ids = set()

        def descend(ident, uncertain=False, nodes=nodes, ids=ids):
            node = nodes[ident]
            if uncertain or not node["children"]:
                ids.update(node["source_ids"])
                return
            children = [nodes[i] for i in node["children"]]
            decisions = inspect(children)
            for child in children:
                if decisions[child["id"]] != "no" or child.get("unclassified"):
                    descend(child["id"], decisions[child["id"]] == "uncertain")

        descend(snapshot["root"], state == "uncertain")
        # Unclassified leaves are inspected even when their parent branch was rejected.
        ids.update(i for n in snapshot["leaves"] if n["unclassified"] for i in n["source_ids"])
        selected[direction] = sorted(ids)
    return {
        "directions": selected,
        "decisions": audit,
        "snapshots": {d: s["version"] for d, s in snapshots.items()},
    }
